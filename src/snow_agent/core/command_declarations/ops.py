"""Operations commands: ``config`` inspection and ``doctor`` diagnostics."""

from __future__ import annotations

from .types import CommandDecl, _flag, _leaf, _value

CONFIG_PATH = _leaf(
    path=("config", "path"),
    summary="Show every core configuration and runtime file path.",
    usage="snow-agent config path [--json]",
    details=(
        "Prints the active configuration directory (and what selected it:"
        " the SNOW_AGENT_CONFIG_DIR environment variable, the development"
        " default ~/.snow-agent-dev or the release default ~/.snow-agent)"
        " plus each core file inside it with existence and permission"
        " metadata. Strictly read-only: nothing is created, so missing"
        " files simply report exists=false."
    ),
    examples=(
        "snow-agent config path",
        "snow-agent config path --json",
    ),
    output=(
        "stdout: one 'label: path [exists|missing]' line per path plus the"
        " config-dir line (text mode); --json: {schema_version, ok,"
        " config_dir, config_dir_source, dev_runtime, paths:{<label>:"
        " {path, kind, exists, mode, size_bytes}}}."
    ),
    side_effects="none (read-only; no directory or file is ever created).",
    next_steps=("snow-agent config show --json",),
)

CONFIG_SHOW = _leaf(
    path=("config", "show"),
    summary="Show the effective configuration, redacted, section by section.",
    usage=(
        "snow-agent config show [--section SECTION] [--config PATH] [--json]"
    ),
    details=(
        "Renders the runtime identity, the relevant environment variables,"
        " the file paths and the effective configuration: hosts (with the"
        " callee-side pairings), registered commands, agent models (key"
        " presence and provider header names only), search providers, job"
        " store counts and the task-daemon liveness. Strictly read-only and"
        " redacted: API keys, key files, pairing tokens, token hashes and"
        " custom header values never appear; a URL-shaped environment value"
        " has user:password userinfo stripped. A corrupt file marks only"
        " its own section invalid; the rest still render."
    ),
    options=(
        _value(
            "--section",
            "SECTION",
            "all | paths | env | hosts | commands | models | search | jobs | daemon.",
            default="all",
        ),
        _value(
            "--config",
            "PATH",
            "Path to a models.yaml file to inspect; overrides the default location.",
        ),
    ),
    examples=(
        "snow-agent config show",
        "snow-agent config show --section models",
        "snow-agent config show --section models --json",
    ),
    output=(
        "stdout: one section per block with key-value rows (text mode);"
        " --json: {schema_version, ok, section, runtime:{version,"
        " dev_runtime, config_dir, config_dir_source}, env:{<VAR>:"
        " {set, value}}, paths:{...}, effective:{hosts:{status,"
        " schema_version, count, legacy_ssh_count, items, pairings},"
        " commands:{status, count, items}, models:{status, config_path,"
        " default_model, model_count, providers:[{id, name, protocol,"
        " base_url, key_source, key_configured, model_count,"
        " header_names}]}, search:{status, config_path, default_provider,"
        " providers, unrecognized}, jobs:{status, db_path, total,"
        " enabled, running}, daemon:{running, pid, listening, port}}}."
    ),
    errors=(("invalid_option_value", "The --section value is not a known section."),),
    side_effects="none (read-only; no directory or file is ever created).",
    next_steps=("snow-agent doctor", "snow-agent config path"),
)

CONFIG = CommandDecl(
    path=("config",),
    summary="Inspect the active configuration, redacted and read-only.",
    usage="snow-agent config SUBCOMMAND",
    details=(
        "Read-only views over the active configuration directory. Commands"
        " never create, modify or unlock anything, and never render key"
        " material: what they show is exactly what the CLI would read."
    ),
    subcommands=(CONFIG_PATH, CONFIG_SHOW),
    examples=(
        "snow-agent config path",
        "snow-agent config show --section models",
    ),
    next_steps=("snow-agent config show --help", "snow-agent doctor"),
)

DOCTOR = _leaf(
    path=("doctor",),
    summary="Run the structured health checks across eight diagnostic domains.",
    usage=(
        "snow-agent doctor [--only CATEGORY] [--network] [--config PATH]"
        " [--timeout DURATION] [--strict] [--json]"
    ),
    details=(
        "Checks the runtime environment (python, git, shell, CLI resolution,"
        " config directory), the agent model configuration and credentials,"
        " the search provider configuration, the task daemon and its task"
        " store, the registered hosts, the six delegation products, the job"
        " store and browser automation (Node, @playwright/cli, Chrome/Edge"
        " and attach readiness)."
        " Grok Build is listed as cursor, grok and grok-build with a shared probe."
        " Native adapter probes can contact their account services. With --network"
        " the paired hosts are probed through their RPC channel and the"
        " configured model endpoints receive one read-only /models call,"
        " each bounded by --timeout. Every warn or fail carries executable"
        " next steps; --strict makes warnings exit non-zero too."
    ),
    options=(
        _value(
            "--only",
            "CATEGORY",
            "Comma-separated domains: env, models, search, daemon, hosts,"
            " adapters, jobs, browser.",
        ),
        _flag(
            "--network",
            "Also probe paired hosts (RPC targets) and model endpoints"
            " (read-only /models).",
        ),
        _value(
            "--config",
            "PATH",
            "Path to a models.yaml file to check; overrides the default location.",
        ),
        _value(
            "--timeout",
            "DURATION",
            "Per-probe timeout for network probes and adapter detection (default 5s).",
            default="5s",
        ),
        _flag(
            "--strict",
            "Exit 1 when any check warns (default: only failures exit 1).",
        ),
    ),
    examples=(
        "snow-agent doctor",
        "snow-agent doctor --only models,daemon",
        "snow-agent doctor --network --timeout 3s --json",
    ),
    output=(
        "stdout: an indented check tree '[PASS]/[WARN]/[FAIL]/[SKIP] id:"
        " summary' with a final summary line and 'next:' steps (text mode);"
        " --json: {schema_version, ok, status: pass|warn|fail, mode:"
        " offline|network, duration_ms, summary:{pass, warn, fail, skip},"
        " categories:[{id, title, status, checks:[{id, label, status,"
        " summary, details, next_steps}]}], next_steps}."
    ),
    errors=(("invalid_option_value", "An unknown --only category was passed."),),
    side_effects="none (read-only; network probes are read-only).",
    next_steps=("snow-agent daemon start", "snow-agent agent setup"),
)
