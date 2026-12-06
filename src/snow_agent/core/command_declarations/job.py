"""Automation job command declarations."""

from __future__ import annotations

from .types import ArgDecl, CommandDecl, _flag, _leaf, _value

JOB_ADD = _leaf(
    path=("job", "add"),
    summary="Create an automation job: scheduled collect, deterministic filter, action.",
    usage=(
        "snow-agent job add NAME (--spec FILE | --every DURATION | --cron EXPR)"
        " [FILTER] [ACTION]"
    ),
    arguments=(
        ArgDecl(
            name="NAME",
            help="Job resource name (letters, digits, '.', '_', '-').",
        ),
    ),
    details=(
        "Registers one automation job in the local job store. The schedule"
        " is either an interval (--every, minimum 10s) or a standard 5-field"
        " cron expression (--cron, with an optional --tz IANA zone; 'local'"
        " is the default). The collector runs a registered command"
        " (--collect-command) or an exec argv from the spec file. The"
        " deterministic filter (default mode 'always': exit 0 matches)"
        " decides whether the follow-up action runs; a non-match ends the"
        " run as 'filtered' with zero action cost. Four action kinds exist:"
        " 'command' / 'exec' run locally (collector stdout becomes stdin"
        " unless pass_collector_stdin is false; SNOW_JOB_NAME, SNOW_JOB_RUN_ID"
        " and SNOW_JOB_TRIGGER expose run metadata), 'agent' runs one"
        " built-in agent turn in the workspace, and 'delegate' submits a"
        " standard delegation task (its idempotency key is"
        " job-<name>-<run-id>), which obeys the existing task FIFO. New jobs"
        " are enabled immediately unless --disabled is passed. A --spec FILE"
        " (JSON or YAML) with {schedule, collector, filter, action,"
        " overlap_policy} is the zero-ambiguity machine contract; the short"
        " parameters cover the common cases."
    ),
    options=(
        _value("--spec", "FILE", "JSON or YAML spec file with schedule/collector/filter/action."),
        _value("--every", "DURATION", "Interval schedule, e.g. 30s, 5m, 2h, 1d (minimum 10s)."),
        _value("--cron", "EXPR", "Standard 5-field cron expression, e.g. '*/15 9-18 * * 1-5'."),
        _value(
            "--tz",
            "TIMEZONE",
            "Timezone for cron schedules: 'local' (default) or an IANA name.",
        ),
        _value(
            "--collect-command",
            "NAME",
            "Collector: a registered command name ('command add' to register).",
        ),
        _value(
            "--filter-mode",
            "MODE",
            "always | exit_code | stdout_nonempty | contains | regex | json_path.",
        ),
        _value(
            "--filter-pattern",
            "VALUE",
            "Substring (contains), regex, or JSON path (json_path).",
        ),
        _value("--filter-value", "VALUE", "Comparison target for json_path ops like eq/gt/exists."),
        _value("--action-kind", "KIND", "command | exec | agent | delegate."),
        _value("--action-command", "NAME", "Registered command name for action-kind command."),
        _value(
            "--action-task",
            "TEXT",
            "Task template for agent/delegate actions ({{collector_stdout}} supported).",
        ),
        _value("--action-cwd", "PATH", "Workspace for agent/delegate actions."),
        _value(
            "--action-agent",
            "AGENT",
            "Target for delegate actions. Grok Build accepts cursor, grok or grok-build.",
        ),
        _value("--action-host", "HOST", "Execution host for delegate actions (default local)."),
        _value("--overlap", "POLICY", "skip (default: one run at a time) or allow."),
        _flag("--disabled", "Create the job disabled (no next run scheduled)."),
    ),
    examples=(
        "snow-agent job add nightly-check --cron '0 9 * * 1-5' --tz Asia/Shanghai"
        " --collect-command repo-status --action-kind command"
        " --action-command repo-status",
        "snow-agent job add inbox-alert --every 5m --collect-command unread"
        " --filter-mode stdout_nonempty --action-kind delegate --action-agent codex"
        " --action-cwd ~/work/mail",
        "snow-agent job add cleanup --spec job.yaml",
    ),
    output=(
        "stdout: the job summary with its first next_run_at (text mode);"
        " --json: {schema_version, ok, job:{name, enabled, schedule,"
        " collector, filter, action, overlap_policy, next_run_at,"
        " last_run_at, last_status, running}}."
    ),
    errors=(
        ("invalid_job_name", "The job name is not a valid resource name."),
        ("job_already_exists", "A job with this name already exists."),
        ("invalid_schedule", "The schedule expression is invalid."),
        ("invalid_job_spec", "The collector, filter or action spec is invalid."),
        ("command_not_found", "A referenced command alias is not registered."),
        ("host_not_found", "The delegate action's host is not registered."),
        ("unknown_agent", "The delegate action's agent is not available."),
    ),
    side_effects=(
        "Writes one row into the local jobs store (jobs.sqlite3) and creates"
        " the state directory if needed."
    ),
    next_steps=("snow-agent job list", "snow-agent job run-now NAME"),
)

JOB_LIST = _leaf(
    path=("job", "list"),
    summary="List configured automation jobs.",
    usage="snow-agent job list [--enabled-only] [--json]",
    details=(
        "Lists every job in name order with its schedule, next and last run"
        " times, last status and whether a run is currently active."
    ),
    options=(_flag("--enabled-only", "Only list enabled jobs."),),
    examples=("snow-agent job list", "snow-agent job list --json"),
    output=(
        "stdout: one summary line per job (text mode); --json: {schema_version,"
        " ok, jobs:[{name, enabled, schedule, next_run_at, last_run_at,"
        " last_status, running}]}."
    ),
    errors=(("job_store_version_too_new", "The jobs store was written by a newer build."),),
    next_steps=("snow-agent job show NAME",),
)

JOB_SHOW = _leaf(
    path=("job", "show"),
    summary="Show one job's full definition and scheduling state.",
    usage="snow-agent job show NAME [--json]",
    arguments=(ArgDecl(name="NAME", help="Job resource name."),),
    details=(
        "Renders the complete job record: schedule, collector, filter and"
        " action specs (as configured, no secrets exist in job specs), plus"
        " scheduling state and last outcome."
    ),
    examples=("snow-agent job show nightly-check --json",),
    output=(
        "stdout: a labeled block per section (text mode); --json: {schema_version,"
        " ok, job:{...full record...}}."
    ),
    errors=(("job_not_found", "The job name is unknown."),),
    next_steps=("snow-agent job history NAME",),
)

JOB_ENABLE = _leaf(
    path=("job", "enable"),
    summary="Enable a job and schedule its next run.",
    usage="snow-agent job enable NAME [--json]",
    arguments=(ArgDecl(name="NAME", help="Job resource name."),),
    details=(
        "Enables the job (idempotent) and computes next_run_at from now,"
        " so re-enabling never backfills missed fires."
    ),
    examples=("snow-agent job enable nightly-check",),
    output=(
        "stdout: the job summary (text mode); --json: {schema_version, ok,"
        " job:{...}}."
    ),
    errors=(("job_not_found", "The job name is unknown."),),
    next_steps=("snow-agent job list",),
)

JOB_DISABLE = _leaf(
    path=("job", "disable"),
    summary="Disable a job; running rounds finish untouched.",
    usage="snow-agent job disable NAME [--json]",
    arguments=(ArgDecl(name="NAME", help="Job resource name."),),
    details=(
        "Disables the job and clears next_run_at (idempotent). An active"
        " run keeps going and reports as usual; the job simply never fires"
        " again until re-enabled."
    ),
    examples=("snow-agent job disable nightly-check",),
    output=(
        "stdout: the job summary (text mode); --json: {schema_version, ok,"
        " job:{...}}."
    ),
    errors=(("job_not_found", "The job name is unknown."),),
    next_steps=("snow-agent job enable NAME",),
)

JOB_RUN_NOW = _leaf(
    path=("job", "run-now"),
    summary="Run one job's full collect → filter → action loop right now.",
    usage="snow-agent job run-now NAME [--json]",
    arguments=(ArgDecl(name="NAME", help="Job resource name."),),
    details=(
        "Executes the job once in the foreground (trigger=manual), writing"
        " the run into the history like a scheduled run. A reentry guard"
        " refuses while another run of the same job is live. The action"
        " runs under the same rules as the scheduler: delegate actions"
        " enter the standard delegation queue with an idempotency key."
    ),
    examples=("snow-agent job run-now nightly-check --json",),
    output=(
        "stdout: the run's outcome summary (text mode); --json: {schema_version,"
        " ok, run:{run_id, job_name, trigger, state, started_at,"
        " finished_at, duration_ms, collector_exit_code, collector_summary,"
        " filter_matched, filter_reason, action_kind, action_result,"
        " error_code, error_message}}."
    ),
    errors=(
        ("job_not_found", "The job name is unknown."),
        ("job_already_running", "Another run of this job is still live."),
    ),
    side_effects=(
        "Executes the collector and (on match) the action; appends one"
        " job_runs row."
    ),
    next_steps=("snow-agent job history NAME",),
)

JOB_HISTORY = _leaf(
    path=("job", "history"),
    summary="Show a job's recent run history, newest first.",
    usage="snow-agent job history NAME [--limit N] [--json]",
    arguments=(ArgDecl(name="NAME", help="Job resource name."),),
    details=(
        "Returns up to --limit (default 20, max 100) recent runs with their"
        " states, durations, collector exit codes, filter verdicts and"
        " action results (credential-free digests)."
    ),
    options=(
        _value("--limit", "N", "How many runs to show (1-100, default 20).", default="20"),
    ),
    examples=("snow-agent job history nightly-check --limit 5 --json",),
    output=(
        "stdout: one line per run (text mode); --json: {schema_version, ok,"
        " job, runs:[...run records...]}."
    ),
    errors=(
        ("job_not_found", "The job name is unknown."),
        ("invalid_option_value", "The --limit value is outside 1-100."),
    ),
    next_steps=("snow-agent job show NAME",),
)

JOB_REMOVE = _leaf(
    path=("job", "remove"),
    summary="Remove a job and its run history.",
    usage="snow-agent job remove NAME [--json]",
    arguments=(ArgDecl(name="NAME", help="Job resource name."),),
    details=(
        "Deletes the job definition and all of its run history. Refuses"
        " while a run is still live on the job."
    ),
    examples=("snow-agent job remove nightly-check",),
    output=(
        "stdout: a removed line (text mode); --json: {schema_version, ok,"
        " removed: true, name}."
    ),
    errors=(
        ("job_not_found", "The job name is unknown."),
        ("job_running", "The job still has a live run."),
    ),
    next_steps=("snow-agent job list",),
)

JOB = CommandDecl(
    path=("job",),
    summary="Deterministic scheduled collect → filter → act automation.",
    usage="snow-agent job SUBCOMMAND",
    details=(
        "Jobs are local automation resources: a schedule (interval or cron)"
        " triggers a collector, a deterministic filter gates the outcome,"
        " and one action of command / exec / agent / delegate runs on a"
        " match. Scheduling happens inside the existing task daemon — one"
        " process, no second background daemon; missed fires never pile up."
    ),
    subcommands=(
        JOB_ADD,
        JOB_LIST,
        JOB_SHOW,
        JOB_ENABLE,
        JOB_DISABLE,
        JOB_RUN_NOW,
        JOB_HISTORY,
        JOB_REMOVE,
    ),
    examples=(
        "snow-agent job add inbox-alert --every 5m --collect-command unread"
        " --filter-mode stdout_nonempty --action-kind delegate"
        " --action-agent codex --action-cwd ~/work/mail",
    ),
    next_steps=(
        "snow-agent job add --help",
        "snow-agent daemon start  # schedules enabled jobs",
    ),
)
