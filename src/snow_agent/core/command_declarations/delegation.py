"""Delegation command declarations."""

from __future__ import annotations

from .types import ArgDecl, CommandDecl, _flag, _leaf, _value

DELEGATE_SUBMIT = _leaf(
    path=("delegate", "submit"),
    summary="Submit one plan as a persistent, queued task.",
    usage=(
        "snow-agent delegate submit --cwd PATH --agent AGENT --title TITLE"
        " (--file FILE | --task TEXT)"
        " [--deliver-from PATH] [--host HOST] [--workflow coding|free]"
        " [--idempotency-key KEY]"
    ),
    details=(
        "The plan file is read on the calling machine, transferred as an immutable"
        " UTF-8 snapshot (max 256 KiB) and executed on the device that owns the"
        " project directory (--host, default local). Submission returns a task id"
        " immediately; the queue and agent rounds continue on the execution"
        " device without the caller staying online. --title is the task's short"
        " human-facing summary shown by task list/show: distill what the task"
        " should do into one line of fewer than 50 characters. --workflow selects"
        " the pipeline and defaults to coding. Any task that may change code must"
        " use coding: unless the user explicitly asks for free, coding is the"
        " correct choice, running the full pipeline of implement, self-test"
        " and a verified git commit. free only hands the prompt to the chosen"
        " agent and runs it, creating no git commit; reserve it for"
        " deliverables that are not code changes, such as running the tests"
        " to produce a report or doing research. The daemon must be running"
        " on the execution device. Explicit selection options apply to this task only."
        " Otherwise the execution device tries the agent's task_config.yaml entries"
        " in order on model rejection or failed agent rounds. With no entries, use"
        " the harness's last selection. Snow follows /model and ZCode follows the"
        " available Desktop choice. Successful choices persist across rounds."
    ),
    options=(
        _value(
            "--cwd",
            "PATH",
            "Execution directory on the execution host. A subdirectory of a"
            " worktree belongs to that worktree's delivery branch.",
            required=True,
        ),
        _value(
            "--deliver-from",
            "PATH",
            "Workspace checked out on the branch that should receive commits"
            " when --cwd is an isolation worktree or temporary branch. Snow"
            " reads the branch from that checkout at submit time and keeps it"
            " if the workspace later switches branches. A branch name is not"
            " accepted. Omit it to deliver to the branch checked out at --cwd"
            " (including a linked worktree on a named branch).",
        ),
        _value(
            "--agent",
            "AGENT",
            "Delegation target: snow, codex, opencode, claude-code, antigravity, zcode,"
            " or Grok Build (cursor, grok, grok-build).",
            required=True,
        ),
        _value(
            "--title",
            "TITLE",
            "Short summary of what this task should do, shown by task list/show."
            " Non-empty single line, fewer than 50 characters; whitespace runs"
            " collapse to one space before the length check.",
            required=True,
        ),
        _value(
            "--file",
            "FILE",
            "Read the plan text from this local file. The path"
            " string as typed is persisted with the task and shown by"
            " task list/show.",
        ),
        _value("--task", "TEXT", "Inline plan text (mutually exclusive with --file)."),
        _value("--host", "HOST", "Execution device: 'local' or a paired device.", default="local"),
        _value(
            "--workflow",
            "WORKFLOW",
            "Delegation pipeline. Default coding: any task that may change code"
            " must use it; the agent implements, self-tests and lands a"
            " verified git commit. free runs the prompt without the commit"
            " stage and creates no git commit; use it only for deliverables"
            " that are not code changes, such as a test report or research.",
            default="coding",
        ),
        _value("--idempotency-key", "KEY", "Deduplicate retries of the same submission."),
        _value(
            "--provider",
            "PROVIDER",
            "Provider id for targets that have one (snow, codex, opencode). Snow requires"
            " --model with it. Omit it"
            " unless the target needs an explicit provider.",
        ),
        _value(
            "--model",
            "MODEL",
            "Model id (OpenCode accepts provider/model). Any explicit model,"
            " provider, reasoning or fast option bypasses task_config.yaml."
            " Otherwise the execution device tries its configured list in order"
            " and uses the harness default when no list is configured.",
        ),
        _value(
            "--reasoning",
            "LEVEL",
            "Thinking strength as the target lists it (e.g. low, medium, high,"
            " xhigh, max). Use with --model for Grok Build and ZCode. Grok Build takes"
            " --reasoning-effort and legacy Cursor uses model-id suffixes."
            " Omit to keep the model's default.",
        ),
        _flag(
            "--fast",
            "Request the fast speed tier where offered. Codex accepts it."
            " Grok Build uses the -fast suffix."
            " Defaults to false.",
        ),
    ),
    examples=(
        "snow-agent delegate submit --cwd /workspace/repo --agent codex"
        " --title 'Fix login failure' --file ./plans/B.md",
        "snow-agent delegate submit --cwd /workspace/repo --agent snow"
        " --title 'Fix login failure' --file ./plans/B.md",
        "snow-agent delegate submit --cwd /workspace/repo --agent opencode"
        " --title 'Verify split-brain handling' --task 'Plan text'",
        "snow-agent delegate submit --cwd /workspace/repo --agent codex --model gpt-6.1-sol"
        " --reasoning high --title 'Add feature B' --file ./plans/B.md",
        "snow-agent delegate submit --cwd /workspace/repo --agent cursor"
        " --model grok-4.7 --reasoning high --fast"
        " --title 'Migrate config loader' --task 'Plan text'",
        "snow-agent delegate submit --host main --cwd /workspace/repo --agent claude-code"
        " --title 'Resolve issue 123' --file ./plans/B.md --idempotency-key issue-123-B",
        "snow-agent delegate submit --cwd /workspace/repo --agent codex --workflow free"
        " --title 'Write test report' --task 'Run the tests and write report.md'",
    ),
    output=(
        "stdout: task id, title, host, project, state, queue position;"
        " --json: the full task view (task_id, seq, host, project, agent, workflow,"
        " state, stage, started_at, terminal_at, title, source_path, queue_position,"
        " blocked_by, session, addenda, plan_adjustments, validation, preflight_commits,"
        " commits, delivery (branch, source checkout, landed head, pending"
        " reason), error, next_steps; model_selection_request when a"
        " selection was submitted or configured;"
        " workspace_occupied when another config directory's task currently"
        " holds the workspace, so this task queues until it finishes)."
    ),
    errors=(
        ("daemon_not_running", "The task daemon on the execution device is not running."),
        (
            "daemon_unreachable",
            "The paired device's daemon could not be reached at its address.",
        ),
        (
            "pairing_ip_changed",
            "The calling device's IP changed since pairing; pair again.",
        ),
        (
            "pairing_rejected",
            "The paired device no longer serves this pairing; pair again.",
        ),
        (
            "ssh_transport_removed",
            "The host is a legacy SSH record and guides re-pairing.",
        ),
        (
            "unsupported_workflow",
            "Workflow must be coding or free.",
        ),
        ("unknown_agent", "The agent is not a delivered delegation target."),
        ("invalid_cwd", "The project path does not exist on the execution device."),
        (
            "delivery_target_unverified",
            "The delivery branch could not be read from a named checkout before"
            " an agent starts. Pass --deliver-from as that workspace. A branch"
            " name, shared history, or worktree path is not sufficient.",
        ),
        ("invalid_task_input", "Empty, oversized or non-UTF-8 plan text."),
        (
            "invalid_task_title",
            "The --title is empty or reaches 50 characters after whitespace normalization.",
        ),
        ("idempotency_conflict", "The idempotency key was reused with different input."),
        (
            "model_selection_unsupported",
            "The target does not accept a task-level selection.",
        ),
        (
            "model_unknown",
            "The ZCode model is not in the resolved catalog. No model request is sent.",
        ),
        (
            "model_unavailable",
            "The ZCode model is outside the current plan or entitlement."
            " An explicit request never switches models.",
        ),
        (
            "agent_model_unavailable",
            "The ZCode plan, model or reasoning fixed at first start is no longer usable.",
        ),
        ("invalid_model_selection", "Snow requires --model with --provider."),
        (
            "model_option_unsupported",
            "The target has no provider dimension or fast tier for the given option.",
        ),
        (
            "task_config_invalid",
            "Correct the execution device's task_config.yaml or specify a model.",
        ),
    ),
    side_effects=(
        "Persists the task on the execution device. coding then starts a"
        " worker that runs the agent and creates verified git commits. free"
        " starts a worker that runs the agent with the prompt and does not"
        " create a git commit."
    ),
    next_steps=(
        "snow-agent task list --cwd PATH",
        "snow-agent task show TASK_ID",
    ),
)

DELEGATE_TARGETS = _leaf(
    path=("delegate", "targets"),
    summary="List delegation targets usable on the execution device.",
    usage="snow-agent delegate targets [--host HOST]",
    details=(
        "Every delivered target name is listed with availability and the result of"
        " its checks. Snow checks the configured default model and key locally. The"
        " cursor, grok and grok-build"
        " names share one Grok Build probe. Unavailable targets include the reason."
    ),
    options=(
        _value("--host", "HOST", "Execution device: 'local' or a paired device.", default="local"),
    ),
    examples=("snow-agent delegate targets", "snow-agent delegate targets --host main --json"),
    output="stdout: one line per target; --json: {schema_version, ok, targets:[...]}.",
    errors=(("host_not_found", "The requested host is not registered."),),
    side_effects="None beyond read-only target probes.",
    next_steps=("snow-agent delegate submit --cwd PATH --agent AGENT --file PLAN.md",),
)

DELEGATE_CONFIG = _leaf(
    path=("delegate", "config"),
    summary="Inspect task_config.yaml and check one harness's default model order.",
    usage="snow-agent delegate config --agent AGENT",
    details=(
        "Run locally on the execution device. Read task_config.path and edit only"
        " task_config.key. Its YAML list is tried in order for new tasks without"
        " explicit model options. An empty list uses the harness default."
        " Each entry needs a model ID. Use the models_command catalog to find"
        " model IDs, reasoning levels (effort), provider and fast support."
        " Omit optional fields to use native defaults. Rerun this command to"
        " validate the file structure and review the order after editing."
        " This check does not verify account access, quota or model IDs."
    ),
    options=(
        _value(
            "--agent", "AGENT",
            "snow, codex, opencode, claude-code, antigravity, zcode or grok-build"
            " (aliases grok and cursor).",
            required=True,
        ),
    ),
    examples=(
        "snow-agent delegate config --agent zcode --json",
        "snow-agent delegate config --agent grok-build",
    ),
    output=(
        "stdout: local path, normalized entries, fields, YAML example and catalog command."
        " --json: {schema_version, ok, task_config:{path, exists, key, entries,"
        " required_fields, optional_fields, example_yaml, models_command}}."
    ),
    errors=(
        ("unknown_agent", "The agent is not a delivered delegation target."),
        ("task_config_invalid", "Check the YAML and the selected harness's entries."),
    ),
    side_effects="None. Offline check without creating a file or starting a task.",
    next_steps=("snow-agent delegate models --agent AGENT --json",),
)


DELEGATE_MODELS = _leaf(
    path=("delegate", "models"),
    summary="List one target's providers, models and thinking strengths.",
    usage="snow-agent delegate models --agent AGENT [--host local]",
    details=(
        "Reads the model catalog on the execution device and normalizes it:"
        " each provider group lists the model ids the target's own CLI"
        " consumes, the reasoning (thinking-strength) levels per model and"
        " whether the fast speed tier exists. Snow lists configured ids from models.yaml"
        " offline. For external agents,"
        " it reflects what the logged-in account can see at query time."
        " claude-code publishes no headless catalog (static --model/--effort"
        " surface only). zcode groups its catalog by Start Plan (live grants)"
        " and Coding Plan (connected plan plus the effective catalog)."
        " The catalog describes native defaults before task_config.yaml overrides."
        " For ZCode, check providers[].plan and availability. Use Start Plan models"
        " only when available and usable is not false. known_models contains"
        " candidates only. A connected individual or team Coding Plan lists"
        " models without checking live quota. ZCode accepts --model and optional"
        " --reasoning. Inspect persistent defaults with delegate config --agent AGENT."
    ),
    options=(
        _value(
            "--agent",
            "AGENT",
            "Delegation target: snow, codex, opencode, claude-code, antigravity, zcode,"
            " or Grok Build (cursor, grok, grok-build).",
            required=True,
        ),
        _value("--host", "HOST", "Query on the execution device itself.", default="local"),
    ),
    examples=(
        "snow-agent delegate models --agent snow --json",
        "snow-agent delegate models --agent codex",
        "snow-agent delegate models --agent zcode",
        "snow-agent delegate models --agent grok --json",
        "snow-agent delegate models --agent opencode",
    ),
    output=(
        "stdout: provider/plan groups with model lines (reasoning levels, fast"
        " marker, plan source and availability status where applicable) and"
        " the resolved or recommended default; --json: {schema_version, ok,"
        " catalog:{agent, source, source_command, provider_mode,"
        " fast_supported, providers:[{provider, models:[{model, reasoning,"
        " default_reasoning, fast}]}], default, notes}}."
    ),
    errors=(
        ("unknown_agent", "The agent is not a delivered delegation target."),
        ("agent_binary_missing", "The target's CLI is not installed on the device."),
        (
            "agent_catalog_unavailable",
            "The native catalog could not be read (login or CLI state); the"
            " error carries the native diagnostic.",
        ),
        ("rpc_op_not_allowed", "Run this query locally on the execution device."),
    ),
    side_effects="None; read-only catalog queries of the logged-in agents.",
    next_steps=(
        "snow-agent delegate config --agent AGENT --json",
        "snow-agent delegate submit --cwd PATH --agent AGENT --model MODEL --file PLAN.md",
    ),
)


TASK_LIST = _leaf(
    path=("task", "list"),
    summary="List one page of tasks: the queue, recoverable failures or history.",
    usage="snow-agent task list [--host HOST] [--cwd PATH] [--type TYPE]"
    " [--limit N] [--cursor CURSOR]",
    details=(
        "Three views selected by --type. queue (default): the live execution"
        " queue - queued, running and manually paused tasks in"
        " execution order, whoever runs first listed first; paused tasks"
        " line up after the waiting ones because resuming re-enqueues them"
        " at their project's tail. failed lists recoverable failed, blocked"
        " and unknown tasks with error codes. Use task show and task resume."
        " history includes these tasks alongside completed and cancelled tasks"
        " in creation order (seq, newest first), merged across the hot"
        " store and the archive; archived rows are marked and carry no"
        " queue position. All views accept --cwd (normalized on the"
        " execution device). Default page size 10, maximum 20; --limit"
        " outside 1..20 and --type outside queue/failed/history are structured"
        " parameter errors. history pages with a keyset cursor; queue"
        " pages by position because its order is live. The header shows the"
        " view name, page count and per-state summary above a horizontal rule."
        " Each task renders as a block separated by blank lines. The first"
        " line carries a display-only zero-padded ordinal (01..20, counted"
        " per page and regenerated on every listing; the task id stays the"
        " identity), a fixed-width state badge (tinted pill on TTY, '[state]'"
        " in plain text), and the task title ('(no title)' when absent) so"
        " all titles align on one column. The second line aligns beneath the"
        " title and joins task id, agent, an optional model pin, stage"
        " (omitted for completed and never-started queued/preflight tasks),"
        " local time window (omitted"
        " when neither start nor end exists: 'MM-DD HH:MM → HH:MM (duration)'"
        " within one day, '→ MM-DD HH:MM' across days, 'MM-DD HH:MM → …'"
        " while running, '→ --' before end exists, '-- → MM-DD HH:MM' when"
        " only terminal exists), and '[archived]' with ' · '. A known model"
        " pin follows the agent: 'model (reasoning)' when both are recorded,"
        " the model alone when the reasoning tier is absent, or"
        " 'reasoning=<tier>' when only the tier is known. ZCode uses the"
        " fixed selection written at start (zcode-model.json, exposed as"
        " model_selection); other agents use the submitted request"
        " (model-selection.json, exposed as model_selection_request). A"
        " queued task can show a persisted request. A ZCode task before its"
        " first start, or any task whose selection file is missing or"
        " unreadable, shows the agent name only and the list still renders."
        " The pin reuses the dim metadata style and is the same plain text"
        " when stdout is not a TTY or NO_COLOR is set. The list reads only"
        " those existing task files; it does not query model catalogs,"
        " account entitlements or native session logs. The third line shows"
        " '↳ PATH' (the --file path string as typed) only when the task has"
        " one. A queued task whose workspace is currently held by another"
        " config directory's task adds '↳ waiting for <config dir> (daemon"
        " pid, task ID)'; it starts on its own once that task releases the"
        " workspace. The text output prints the full next-page command; --json"
        " adds pagination: {limit, has_more, next_cursor} and the served type."
        " model_selection_request and model_selection are present only when"
        " that task has the corresponding data; an older executor that omits"
        " them renders as agent-only."
    ),
    options=(
        _value("--host", "HOST", "Execution device: 'local' or a paired device.", default="local"),
        _value("--cwd", "PATH", "Project root on the execution host to filter by."),
        _value("--type", "TYPE", "'queue' (default), 'failed' or 'history'.", default="queue"),
        _value("--limit", "N", "Page size, 1-20 (default 10).", default="10"),
        _value("--cursor", "CURSOR", "Page token from the previous list result."),
    ),
    examples=(
        "snow-agent task list --cwd /workspace/repo --json",
        "snow-agent task list --limit 20",
        "snow-agent task list --type failed",
        "snow-agent task list --type history",
    ),
    output=(
        "stdout: view header with state summary and rule, one block per task"
        " (ordinal, fixed-width state badge, title; task id · agent ·"
        " model pin · stage · time window; '↳ PATH' when present; '↳ waiting"
        " for ...' while another config directory's task holds the workspace)"
        " plus the next-page command; --json:"
        " {schema_version, ok, type, tasks:[{task_id, seq, host, project, agent,"
        " workflow, state, stage, started_at, terminal_at, title, source_path,"
        " archived?, model_selection_request?, model_selection?,"
        " workspace_occupied?, error_code?}],"
        " pagination:{limit, has_more, next_cursor}}."
    ),
    errors=(
        ("invalid_cwd", "The filter path does not exist on the execution device."),
        ("invalid_cursor", "The cursor is malformed or was issued for another view or filter."),
        ("invalid_option_value", "Use --limit 1..20 and --type queue/failed/history."),
    ),
    side_effects="None.",
    next_steps=("snow-agent task show TASK_ID",),
)

TASK_SHOW = _leaf(
    path=("task", "show"),
    summary="Show one task's stage, results, session and blockers.",
    usage="snow-agent task show TASK_ID [--host HOST]",
    details=(
        "The unified progress and final-conclusion view: title (the caller's"
        " short summary, '--' when absent), state, stage, queue position,"
        " retry budget, blocking reason, validation command results,"
        " commit hashes per repository, and the native agent session with a"
        " viewing hint. start and end times render as MM-DD/HH:mm in the"
        " running CLI's local time ('--' before the moment exists or cannot"
        " be recovered; start = first execution, end = the terminal time)."
        " plan shows the plan path string submitted with --file, as typed"
        " ('--' for inline --task or legacy tasks; the internal snapshot path"
        " is never displayed). Hot tasks are shown first; a task id that only"
        " exists in the archive is shown with archived=true and its archive"
        " location. Paused tasks and failures hold no queue slot: their queue_position and"
        " blocked_by are null and next_steps point at task resume."
        " Long configuration paths use a private short socket under /tmp."
        " If even that path is too long, ipc_socket_path_too_long fails"
        " the task without spending retries. A queued"
        " task whose workspace is held by another config directory's task"
        " shows workspace_occupied with that holder and keeps retrying on its"
        " own; no action is needed."
    ),
    arguments=(ArgDecl(name="TASK_ID", help="Task id returned by delegate submit."),),
    options=(
        _value("--host", "HOST", "Execution device: 'local' or a paired device.", default="local"),
    ),
    examples=("snow-agent task show t-0000000000000000 --json",),
    output=(
        "stdout: task summary; --json: {schema_version, ok, task_id, seq, host, project,"
        " agent, workflow, state, stage, started_at, terminal_at, title, source_path,"
        " queue_position, blocked_by, workspace_occupied?, retry, session,"
        " plan_adjustments, validation, preflight_commits, commits, error,"
        " next_steps, saved_changes?, archived?, archive_path?}."
    ),
    errors=(("task_not_found", "No task with this id exists on the execution device."),),
    side_effects="None.",
    next_steps=("snow-agent task resume TASK_ID", "snow-agent task pause TASK_ID"),
)

TASK_CANCEL = _leaf(
    path=("task", "cancel"),
    summary="Cancel a task; live tasks stop first, then cancel.",
    usage="snow-agent task cancel TASK_ID [--host HOST]",
    details=(
        "Cancelling shares the stop flow with pause and delete: the agent"
        " process groups are stopped, writes are verified ended, and this"
        " task's own uncommitted changes are rolled back programmatically"
        " (user changes that predate the task, other tasks' work and finished"
        " commits are kept). A queued, paused or review-state task without a"
        " live worker cancels immediately, even while the daemon is stopped."
        " Cancelling a completed task is accepted and records"
        " previous_state=completed while keeping its results and commits;"
        " cancelling a cancelled task is idempotent. When changes cannot be"
        " attributed (stopped before the rollback baseline was frozen, or the"
        " baseline drifted), the task stays in its current state with the"
        " request persisted and a structured stop_rollback_unsafe error; fix"
        " the workspace and run the same command again."
    ),
    arguments=(ArgDecl(name="TASK_ID", help="Task id."),),
    options=(
        _value("--host", "HOST", "Execution device: 'local' or a paired device.", default="local"),
    ),
    examples=("snow-agent task cancel t-0000000000000000",),
    output=(
        "stdout: cancellation result (cancelled_now, previous_state, note);"
        " --json: {schema_version, ok, ...}."
    ),
    errors=(
        ("task_not_found", "No task with this id exists."),
        ("stop_rollback_unsafe", "Changes could not be attributed; fix the workspace and retry."),
    ),
    side_effects=(
        "Stops the task's agent process group and rolls back this task's"
        " uncommitted changes; finished git commits are never rewritten."
    ),
    next_steps=("snow-agent task show TASK_ID",),
)

TASK_APPEND = _leaf(
    path=("task", "append"),
    summary="Add an instruction to a snow or zcode task.",
    usage="snow-agent task append TASK_ID --message TEXT [--host HOST]",
    details=(
        "Supplement or correct the original task before implementation is accepted. "
        "Snow steers the current implementation round. ZCode stops it and continues "
        "in its native session when available. Queued or preflight tasks pick up "
        "instructions at implementation. Paused tasks need resume. Check addenda "
        "in task show for delivery progress."
    ),
    arguments=(ArgDecl(name="TASK_ID", help="Task id."),),
    options=(
        _value("--message", "TEXT", "Non-empty UTF-8 text without NUL, up to 16 KiB.",
               required=True),
        _value("--host", "HOST", "Execution device: 'local' or a paired device.", default="local"),
    ),
    examples=('snow-agent task append t-0000000000000000 --message "Test the new path."',),
    output="--json: {schema_version, ok, task_id, seq, state, stage, delivery}.",
    errors=(
        ("task_not_found", "No task with this id exists."),
        ("append_agent_unsupported", "Only snow and zcode support additional instructions."),
        ("invalid_task_state", "The task is already closed."),
        ("append_stage_not_allowed", "Implementation is already accepted or finished."),
        ("invalid_task_input", "Check the instruction text and size."),
    ),
    side_effects="Saves an instruction without rolling back changes or spending a retry.",
    next_steps=("snow-agent task show TASK_ID",),
)

TASK_PAUSE = _leaf(
    path=("task", "pause"),
    summary="Pause a task: stop it, roll back its changes, free the queue.",
    usage="snow-agent task pause TASK_ID [--host HOST]",
    details=(
        "Pause uses the same stop flow as cancel: stop the agent groups,"
        " verify writes ended, roll back this task's uncommitted changes"
        " (foreign edits and finished commits are kept). The task then enters"
        " paused: it keeps its input, session and verified facts, holds no"
        " project queue slot and is never restarted automatically - later"
        " tasks of the same project run independently. Pausing an already paused task is"
        " idempotent; completed/cancelled tasks reject pause. When changes"
        " cannot be attributed, the same structured stop_rollback_unsafe error"
        " as cancel is returned and the request stays pending."
    ),
    arguments=(ArgDecl(name="TASK_ID", help="Task id."),),
    options=(
        _value("--host", "HOST", "Execution device: 'local' or a paired device.", default="local"),
    ),
    examples=("snow-agent task pause t-0000000000000000",),
    output="stdout: pause result; --json: {schema_version, ok, state, paused_now}.",
    errors=(
        ("task_not_found", "No task with this id exists."),
        ("invalid_task_state", "The task is completed or cancelled."),
        ("stop_rollback_unsafe", "Changes could not be attributed; fix the workspace and retry."),
    ),
    side_effects=(
        "Stops the task's agent process group and rolls back this task's"
        " uncommitted changes; the task releases its project queue slot."
    ),
    next_steps=("snow-agent task resume TASK_ID",),
)

TASK_DELETE = _leaf(
    path=("task", "delete"),
    summary="Delete a task in any state, or its archive; idempotent.",
    usage="snow-agent task delete TASK_ID [--host HOST]",
    details=(
        "Deletion runs the stop flow first for live tasks, then removes the"
        " task record, its attempts/reports/steps, its task directory and its"
        " scheduling entry - including any archive of it. The workspace, git"
        " commits and the agent's own native session library are never touched."
        " The idempotency key becomes a tombstone: resubmitting the same key"
        " returns task_deleted; a new key submits a new task. Deleting an"
        " unknown id succeeds with deleted=false so a lost HTTP response can"
        " be retried safely."
    ),
    arguments=(ArgDecl(name="TASK_ID", help="Task id."),),
    options=(
        _value("--host", "HOST", "Execution device: 'local' or a paired device.", default="local"),
    ),
    examples=("snow-agent task delete t-0000000000000000",),
    output="stdout: deletion result; --json: {schema_version, ok, deleted}.",
    errors=(
        ("stop_rollback_unsafe", "Changes could not be attributed; fix the workspace and retry."),
    ),
    side_effects=(
        "Removes the task's rows, directories and archive; never modifies the"
        " project workspace or git history."
    ),
    next_steps=("snow-agent task list",),
)

TASK_RESUME = _leaf(
    path=("task", "resume"),
    summary="Verify a failed/paused/blocked/unknown task and continue it.",
    usage="snow-agent task resume TASK_ID [--deliver-from PATH] [--host HOST]",
    details=(
        "Resume first re-verifies recorded facts (processes stopped, reports,"
        " git baselines), then requeues the task at the current queue tail of"
        " its project - it never preempts a running task or jumps ahead of"
        " waiting ones, and its immutable history order (seq) is unchanged."
        " A fresh retry cycle opens: the same bounded budget as automatic"
        " retries applies again. It reuses the native session when one is"
        " still valid; without a session the implementation restarts from the"
        " immutable plan and verified facts, and a commit stage without a"
        " session opens a session that only reports the remaining commits."
        " Completed and cancelled tasks are never resumed; a queued or running"
        " task rejects resume. If a later task moved a repository off this"
        " task's frozen baseline, resume returns resume_not_ready and keeps"
        " its prior state untouched. Saved work is applied under lock only if"
        " the checkout allows it. A task blocked with"
        " delivery_target_required resumes only with --deliver-from pointing"
        " at the workspace checked out on the branch that should receive the"
        " commits; Snow reads that checkout and does not accept a branch name."
    ),
    arguments=(ArgDecl(name="TASK_ID", help="Task id."),),
    options=(
        _value("--host", "HOST", "Execution device: 'local' or a paired device.", default="local"),
        _value(
            "--deliver-from",
            "PATH",
            "Workspace checked out on the delivery branch. Required when the"
            " task has no verified target yet. Ignored as a retarget when the"
            " task is already bound to that same branch.",
        ),
    ),
    examples=("snow-agent task resume t-0000000000000000",),
    output="stdout: resume verdict; --json: {schema_version, ok, state, stage, verification}.",
    errors=(
        ("task_not_found", "No task with this id exists."),
        ("invalid_task_state", "The task is queued/running/completed/cancelled."),
        ("resume_not_ready", "Verification cannot continue the task yet."),
    ),
    side_effects=(
        "Requeues the task on the execution device at its project's queue"
        " tail; a worker continues the verified stage."
    ),
    next_steps=("snow-agent task show TASK_ID",),
)

TASK_REPORT = _leaf(
    path=("task", "report"),
    summary="Report a task result from any local shell that knows the task id.",
    usage=(
        "snow-agent task report TASK_ID"
        " (--stage done|implemented --summary TEXT"
        " | --stage implemented|committed --evidence-file FILE)"
    ),
    details=(
        "Any local shell can report. SNOW_TASK_SOCKET and the task environment are "
        "not required. Pass the task id. A repeated equivalent report is accepted; "
        "a task that is already finished returns already completed instead of failing.\n\n"
        "DONE (free tasks): --summary is required non-empty text. The task becomes "
        "completed and leaves the queue. Do not assume a later commit. A chat reply "
        "is not completion. --stage implemented with a summary is accepted as the "
        "same free completion.\n\n"
        "IMPLEMENTED (coding), simple form: --summary is enough. Snow records the "
        "summary and the current Git snapshots, then the existing commit round "
        "continues. plan_adjustments, tests, tests_passed and no_change are not "
        "required on this form.\n\n"
        "IMPLEMENTED evidence file (coding, optional): UTF-8 JSON, at most 256 KiB, "
        "inside the task directory. schema_version: 1; summary; plan_adjustments; "
        "tests; tests_passed: true; no_change: boolean matching the worktree. "
        "When SNOW_TASK_SOCKET is set, evidence files use that exact endpoint."
        " An unreachable endpoint returns task_ipc_unreachable. "
        "Without it, the same checks run locally against the active round.\n\n"
        "COMMITTED (coding commit round, unchanged): schema_version: 1; "
        "commit_message: non-empty UTF-8 text, at most 64 KiB. Reporting commits "
        "the accepted implementation. Do not run git commit yourself. Identical "
        "reports return the same receipt; different content in an accepted round "
        "is rejected. tests_passed is not a committed field."
    ),
    arguments=(ArgDecl(name="TASK_ID", help="Task id."),),
    options=(
        _value(
            "--stage",
            "STAGE",
            "done (free), implemented (coding), or committed (coding commit round).",
            required=True,
        ),
        _value(
            "--summary",
            "TEXT",
            "Result text. Required for --stage done. Enough for a coding implemented report.",
        ),
        _value(
            "--evidence-file",
            "FILE",
            "Evidence JSON. Required for --stage committed. Optional detailed form "
            "for coding implemented.",
        ),
    ),
    examples=(
        'snow-agent task report t-0000000000000000 --stage done --summary "Branch diff synced"',
        'snow-agent task report t-0000000000000000 --stage implemented'
        ' --summary "Implemented the plan"',
        'snow-agent task report "$SNOW_TASK_ID" --stage implemented'
        ' --evidence-file "$SNOW_TASK_DIR/products/implemented.json"',
        'snow-agent task report "$SNOW_TASK_ID" --stage committed'
        ' --evidence-file "$SNOW_TASK_DIR/products/committed.json"',
    ),
    output="stdout: acceptance receipt; --json: {schema_version, ok, status, receipt_id}.",
    errors=(
        ("task_not_found", "No local task has this id."),
        ("task_ipc_unreachable", "The in-round socket is set but not accepting."),
        ("stale_attempt", "The token or round no longer matches."),
        ("invalid_stage", "The stage does not apply to this task."),
        ("addendum_pending", "Apply pending instructions and report again."),
        ("report_conflict", "A different report for this round already exists."),
        ("invalid_evidence", "Fix the named missing or invalid field and retry."),
        ("change_list_mismatch", "no_change disagrees with actual Git changes."),
        ("commit_precondition_failed", "Workspace or HEAD changed since acceptance."),
        ("repository_set_changed", "The project repository set changed."),
        ("git_failed", "A Git operation or hook failed; fix it and retry."),
    ),
    side_effects=(
        "Persists the report. done marks a free task completed. implemented records "
        "snapshots so the commit round can continue. committed commits the accepted "
        "changes before returning success."
    ),
    next_steps=("snow-agent task show TASK_ID",),
)

DELEGATE = CommandDecl(
    path=("delegate",),
    summary="Delegate tasks and inspect models and task_config.yaml defaults.",
    usage="snow-agent delegate SUBCOMMAND [OPTIONS]",
    details=(
        "Delegation runs a task on the device that owns the project. --workflow"
        " selects the pipeline and defaults to coding: any task that may change"
        " code must use coding, where the agent implements, self-tests and"
        " lands a verified git commit. free just runs the prompt in the agent"
        " and creates no git commit; reserve it for deliverables that are not"
        " code changes, such as a test report or research. Delivered targets"
        " are snow, codex, opencode, claude-code, antigravity, zcode and Grok Build."
        " Grok Build accepts cursor, grok and grok-build for the same target."
        " Both workflows apply to every delivered target."
    ),
    subcommands=(DELEGATE_SUBMIT, DELEGATE_TARGETS, DELEGATE_MODELS, DELEGATE_CONFIG),
)

TASK = CommandDecl(
    path=("task",),
    summary="Inspect, append instructions to, and control delegated tasks.",
    usage="snow-agent task SUBCOMMAND [OPTIONS]",
    details=(
        "Tasks are persistent: list/show work after the caller disconnects."
        " The fixed queue is internal; same-project tasks run strictly in"
        " enqueue order. Failed executions retry a bounded number of times"
        " and then leave the queue for 'task list --type failed'. Cancel, pause and"
        " delete share one stop flow that also rolls back the task's own"
        " uncommitted changes. Terminal history is archived after 20 entries"
        " and stays reachable through 'task list --type history' and"
        " 'task show'."
    ),
    subcommands=(
        TASK_LIST,
        TASK_SHOW,
        TASK_CANCEL,
        TASK_APPEND,
        TASK_PAUSE,
        TASK_DELETE,
        TASK_RESUME,
        TASK_REPORT,
    ),
)
