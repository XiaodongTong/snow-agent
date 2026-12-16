"""Declarations for the task-level evaluation baseline."""

from __future__ import annotations

from .types import ArgDecl, CommandDecl, _leaf, _value

EVAL_RUN = _leaf(
    path=("eval", "run"),
    summary="Run the fixed task set and write one checklist record.",
    usage=(
        "snow-agent eval run --model ID --reasoning LEVEL --output PATH"
        " [--config PATH] [--tasks DIR] [--repeats N] [--timeout DURATION] [--name NAME]"
    ),
    details=(
        "Copies each task snapshot into a new temporary git repository and runs"
        " agent run in Auto mode. Model id and thinking level are required and"
        " are not taken from a saved default. The command does not pass --goal,"
        " --continue or --session. Repeats default to 3 and the process timeout"
        " defaults to 45m. A killed process is kept and labeled timeout."
        " The external check runs after the process exits. Real baselines pass"
        " --config llm/models.yaml and a model listed in that file."
    ),
    options=(
        _value("--model", "ID", "Model id for every run. Required.", required=True),
        _value("--reasoning", "LEVEL", "Thinking level for every run. Required.", required=True),
        _value("--config", "PATH", "models.yaml to pass to agent run."),
        _value("--tasks", "DIR", "Task set directory. Defaults to eval/tasks in this checkout."),
        _value("--repeats", "N", "Repeats per task. Default 3.", default="3"),
        _value("--timeout", "DURATION", "Process timeout. Default 45m.", default="45m"),
        _value("--output", "PATH", "Checklist record to write. Required.", required=True),
        _value("--name", "NAME", "Name used when this record is compared."),
    ),
    examples=(
        "snow-agent eval run --config llm/models.yaml --model gpt-6-luna"
        " --reasoning medium --output /tmp/baseline.json",
    ),
    output=(
        "Writes one JSON record. --json prints {schema_version, ok, output,"
        " manifest, snow_revision, runs}. Each run has snapshot_hash, session_id,"
        " wall_ms, ledger, tool_batches, tool_calls and usage when known."
    ),
    errors=(
        ("eval_task_set_missing", "The task set directory is missing or empty."),
        ("invalid_arguments", "Model id or thinking level was omitted."),
        ("invalid_duration", "The timeout is not a duration."),
    ),
    side_effects=(
        "Writes the output record. Creates and deletes temporary git repositories."
        " Does not modify the task snapshots."
    ),
    next_steps=("snow-agent eval score RECORD --help",),
)

EVAL_SCORE = _leaf(
    path=("eval", "score"),
    summary="Store one human score on a checklist run.",
    usage=(
        "snow-agent eval score RECORD --task ID --repeat N"
        " --root-cause yes|no --evidence complete|incomplete --nudge yes|no"
        " [--saw-cause yes|no]"
    ),
    details=(
        "Writes the score into the record. The score is not stored in the"
        " session database. saw-cause records whether the root cause was"
        " already visible; it does not turn a turn_stalled run into a success."
    ),
    arguments=(ArgDecl(name="RECORD", help="Checklist record path."),),
    options=(
        _value("--task", "ID", "Task id. Required.", required=True),
        _value("--repeat", "N", "Repeat index, starting at 1. Required.", required=True),
        _value("--root-cause", "yes|no", "Whether the root cause is correct. Required.", required=True),
        _value(
            "--evidence", "complete|incomplete",
            "Whether the evidence is complete. Required.", required=True,
        ),
        _value("--nudge", "yes|no", "Whether a person still had to prompt the agent. Required.", required=True),
        _value("--saw-cause", "yes|no", "Whether the root cause was already visible."),
    ),
    examples=(
        "snow-agent eval score /tmp/baseline.json --task single-defect --repeat 1"
        " --root-cause yes --evidence complete --nudge no",
    ),
    output="Updates RECORD. --json prints the updated run label.",
    errors=(("eval_run_not_found", "No run matches the task id and repeat."),),
    side_effects="Rewrites the checklist record. Does not touch the session database.",
    next_steps=("snow-agent eval report LEFT RIGHT",),
)

EVAL_REPORT = _leaf(
    path=("eval", "report"),
    summary="Compare two checklist records that share one manifest.",
    usage="snow-agent eval report LEFT RIGHT",
    details=(
        "Stops without a verdict when the manifests differ or any run is still"
        " pending. Otherwise reports success rate and false-stop rate for each"
        " task and for the whole set, min/median/max wall clock and tokens of"
        " successful runs, and the wall-clock and known-token sums of every run."
        " A drop in batch count is not an improvement. A faster group that is"
        " wrong, a false stop, a timeout or an error is not ranked ahead of a"
        " group with a higher success rate."
    ),
    arguments=(
        ArgDecl(name="LEFT", help="First checklist record."),
        ArgDecl(name="RIGHT", help="Second checklist record."),
    ),
    examples=("snow-agent eval report /tmp/before.json /tmp/after.json"),
    output=(
        "--json prints {compared, reason, verdict, rates, ranking, consumption}."
        " consumption is present even when there is no verdict."
    ),
    errors=(),
    side_effects="None. Reads the two records.",
    next_steps=("snow-agent eval score RECORD --help",),
)

EVAL = CommandDecl(
    path=("eval",),
    summary="Run and compare the fixed task-level baseline.",
    usage="snow-agent eval SUBCOMMAND",
    details=(
        "A fixed four-task set, external checks, human scores and a"
        " cross-version report. Comparison uses process wall clock and usage"
        " from the run record, not the sum of saved-step timings."
    ),
    subcommands=(EVAL_RUN, EVAL_SCORE, EVAL_REPORT),
    examples=("snow-agent eval run --help",),
    next_steps=("snow-agent eval run --help", "snow-agent eval report --help"),
)
