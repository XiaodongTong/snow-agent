"""Task contracts: evidence schemas, validation policy and agent prompts.

Prompts stay thin so the plan itself stays primary. They still enforce the
delegation contract: immutable plan snapshot, goals/acceptance never shrink,
and a text reply never replaces a stage report. The preflight pending-commit
prompt is the one round without a report: Snow checks its result in Git.
"""

from __future__ import annotations

import importlib.metadata
import json
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any

from . import task_git
from .errors import SnowError
from .runtime_exec import is_frozen

EVIDENCE_SCHEMA_VERSION = 1
MAX_INPUT_BYTES = 256 * 1024
MAX_EVIDENCE_BYTES = 256 * 1024


def load_input_text(raw: bytes) -> str:
    """Decode a plan snapshot (UTF-8) and enforce the size limit."""
    if not raw:
        raise SnowError(
            "invalid_task_input",
            "The task input is empty.",
            next_steps=("Provide a non-empty --task text or --file content.",),
        )
    if len(raw) > MAX_INPUT_BYTES:
        raise SnowError(
            "invalid_task_input",
            f"The task input exceeds {MAX_INPUT_BYTES} bytes.",
            next_steps=("Split the plan or reference project files instead of inlining them.",),
        )
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as err:
        raise SnowError(
            "invalid_task_input",
            "The task input is not valid UTF-8 text.",
            next_steps=("Save the plan file as UTF-8.",),
        ) from err


REPORT_HELP = "Read 'snow-agent task report --help', fix the report and retry in this round."


def parse_evidence(data: dict[str, Any], stage: str) -> dict[str, Any]:
    """Validate the version before interpreting a stage report."""
    if not isinstance(data, dict) or type(data.get("schema_version")) is not int or (
        data["schema_version"] != EVIDENCE_SCHEMA_VERSION
    ):
        raise SnowError(
            "invalid_evidence",
            f"The {stage} evidence needs schema_version {EVIDENCE_SCHEMA_VERSION}.",
            next_steps=(REPORT_HELP,),
        )
    return data


def _required_text(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise SnowError(
            "invalid_evidence", f"{key} must be non-empty text without NUL bytes.",
            next_steps=(f"Supply {key} in the evidence JSON. {REPORT_HELP}",),
        )
    return value


def validate_implemented_evidence(
    data: dict[str, Any], *, snapshots: dict[str, task_git.RepoSnapshot],
) -> dict[str, Any]:
    """Check the agent's self-test statement and actual workspace changes."""
    parse_evidence(data, "implemented")
    for key in ("summary", "plan_adjustments", "tests"):
        _required_text(data, key)
    if data.get("tests_passed") is not True:
        raise SnowError(
            "invalid_evidence", "tests_passed must be true after successful self-tests.",
            next_steps=("Finish the required tests, fix failures, then report tests_passed true.",),
        )
    no_change = data.get("no_change")
    if not isinstance(no_change, bool):
        raise SnowError(
            "invalid_evidence", "no_change must be a boolean.", next_steps=(REPORT_HELP,),
        )
    actual_no_change = all(not snapshot.changes for snapshot in snapshots.values())
    if no_change != actual_no_change:
        raise SnowError(
            "change_list_mismatch", "no_change does not match the actual Git workspace.",
            next_steps=(
                "Inspect git status in the project repositories; set no_change true only"
                " when all repositories have no changes, then retry this report.",
            ),
        )
    return {"no_change": no_change}


def validate_committed_evidence(data: dict[str, Any]) -> str:
    """The agent supplies a message; Snow owns repository paths and hashes."""
    parse_evidence(data, "committed")
    message = _required_text(data, "commit_message")
    if len(message.encode("utf-8")) > 64 * 1024:
        raise SnowError(
            "invalid_evidence", "commit_message must be at most 64 KiB.",
            next_steps=("Shorten commit_message and retry this report.",),
        )
    return message


def read_evidence_file(path: Path) -> dict[str, Any]:
    """Read and size-check one evidence JSON file."""
    try:
        raw = path.read_bytes()
    except OSError as err:
        raise SnowError(
            "invalid_evidence", "The evidence file cannot be read.",
            next_steps=("Write a readable UTF-8 JSON file inside $SNOW_TASK_DIR.",),
        ) from err
    if len(raw) > MAX_EVIDENCE_BYTES:
        raise SnowError(
            "invalid_evidence",
            f"The evidence file exceeds {MAX_EVIDENCE_BYTES} bytes.",
        )
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        raise SnowError(
            "invalid_evidence",
            f"The evidence file {path.name!r} is not valid UTF-8 JSON.",
            next_steps=("Use the JSON fields shown by 'snow-agent task report --help'.",),
        ) from err
    if not isinstance(data, dict):
        raise SnowError("invalid_evidence", "The evidence file must contain a JSON object.")
    return data


# ---- prompt construction -----------------------------------------------------


def _report_entry(task_id: str, stage: str, cli_argv: list[str]) -> str:
    cli = shlex.join(cli_argv)
    return (
        f"Report via `{cli} task report {shlex.quote(task_id)} --stage {stage}`. "
        f"See `{cli} task report --help` for required fields and usage. "
        "Fix errors and retry until accepted.\n"
    )


def build_implement_prompt(
    *, task_id: str, input_path: Path, task_dir: Path, cli_argv: list[str],
) -> str:
    return (
        f"Goal: Complete the plan at {input_path}.\n"
        "Requirements:\n"
        "- Review the plan against the current code before implementing. Keep its goals "
        "and acceptance criteria unchanged; adapt implementation details to current code.\n"
        "- Run the required self-tests and make them pass.\n"
        "- Do not modify the original plan file.\n"
        "- Update relevant harnesses, including tests, docs and instructions; leave none "
        "that conflict with the implementation.\n"
        "- Do not run git commit.\n"
        + _report_entry(task_id, "implemented", cli_argv)
    )


def build_commit_prompt(
    *, task_id: str, task_dir: Path, cli_argv: list[str],
) -> str:
    return (
        "Goal: Review the current changes and prepare an accurate commit message.\n"
        "Requirements: Summarize the actual changes. Do not modify code or the original "
        "plan file. Do not run git commit.\n"
        + _report_entry(task_id, "committed", cli_argv)
    )


PENDING_COMMIT_GOAL = (
    "Goal: Commit the uncommitted changes that already exist in these repositories"
)


def build_pending_commit_prompt(*, repos: list[str]) -> str:
    """Preflight round: commit changes found before the task, nothing else.

    The plan is not part of this round; implementation starts afterwards in
    its own session on top of the resulting commits.
    """
    listed = "".join(f"- {repo}\n" for repo in repos)
    return (
        f"{PENDING_COMMIT_GOAL} before a delegated task starts:\n"
        + listed
        + "Requirements:\n"
        "- Review the existing changes and commit all of them with git, including\n"
        "  untracked files, using accurate commit messages. Several commits are fine.\n"
        "- Commit the changes exactly as they are. Do not edit, revert, discard or stash\n"
        "  anything, and do not create other files.\n"
        "- Stay on the current branch. Do not amend, rebase, reset or push.\n"
        "- Do not start any other work. When done, `git status --porcelain` must be\n"
        "  empty in every listed repository.\n"
    )


def build_missing_report_prompt(
    *, task_id: str, stage: str, task_dir: Path, cli_argv: list[str],
) -> str:
    plan = f" for the plan at {task_dir / 'input.md'}" if stage == "implemented" else ""
    remaining = (
        "If implementation is unfinished, complete the plan and pass self-tests before reporting. "
        if stage == "implemented" else
        "Prepare an accurate commit message for the current changes. Do not modify code. "
    )
    return (
        f"Goal: Submit the missing {stage} report{plan}.\n"
        "Requirements: Do not repeat completed work. " + remaining
        + "Do not modify the original plan file. Do not run git commit.\n"
        + _report_entry(task_id, stage, cli_argv)
    )


def build_credential_recovery_prompt(
    *, task_id: str, stage: str, task_dir: Path, cli_argv: list[str],
) -> str:
    """Continuation prompt after a mid-round gateway credential expiry."""
    if stage == "implemented":
        return (
            f"Goal: Continue the interrupted work for the plan at {task_dir / 'input.md'}.\n"
            "Requirements:\n"
            "- The previous round ended because the session credential expired; continue from"
            " the existing conversation context and workspace state without repeating completed"
            " work.\n"
            "- Complete the plan, pass the required self-tests, and update relevant harnesses"
            " (tests, docs and instructions).\n"
            "- Do not modify the original plan file. Do not run git commit.\n"
            + _report_entry(task_id, "implemented", cli_argv)
        )
    return (
        "Goal: Continue preparing the commit message for the current changes.\n"
        "Requirements:\n"
        "- The previous round ended because the session credential expired; continue from"
        " the existing conversation context.\n"
        "- Summarize the actual changes. Do not modify code or the original plan file."
        " Do not run git commit.\n"
        + _report_entry(task_id, "committed", cli_argv)
    )


def build_pending_commit_recovery_prompt(*, repos: list[str]) -> str:
    """Continuation prompt for a preflight pending-commit round after credential expiry."""
    listed = "".join(f"- {repo}\n" for repo in repos)
    return (
        f"{PENDING_COMMIT_GOAL} before a delegated task starts:\n"
        + listed
        + "Requirements:\n"
        "- The previous round ended because the session credential expired; continue from\n"
        "  the existing conversation context and commit any remaining listed changes\n"
        "  (including untracked files) with accurate commit messages.\n"
        "- Commit the changes exactly as they are. Do not edit, revert, discard or stash\n"
        "  anything, and do not create other files.\n"
        "- Stay on the current branch. Do not amend, rebase, reset or push.\n"
        "- Do not start any other work. When done, `git status --porcelain` must be\n"
        "  empty in every listed repository.\n"
    )


def build_free_credential_recovery_prompt() -> str:
    """Continuation prompt for a free-workflow round after credential expiry."""
    return (
        "Goal: Continue the interrupted task from the existing conversation context.\n"
        "Requirements: The previous round ended because the session credential expired."
        " Resume where you left off and finish the submitted task without repeating"
        " completed work.\n"
    )


# Appended by the worker onto every agent prompt. The caller's text stays intact.
ADDENDUM_MARK = "Snow additional instructions"


def append_instructions(prompt: str, instructions: list[tuple[int, str]]) -> str:
    if not instructions:
        return prompt
    return (
        f"{prompt}\n\n{ADDENDUM_MARK}\n"
        "These user instructions were added after submission. They supplement the original "
        "task and take precedence in case of conflict.\n"
        + "\n".join(f"Instruction #{seq}:\n{text}" for seq, text in instructions)
    )


def build_addendum_prompt(*, task_id: str, input_path: Path, cli_argv: list[str]) -> str:
    return (
        f"Goal: Apply the additional instructions below and complete the plan at {input_path}.\n"
        "Do not repeat completed work. Run and pass the required self-tests. Update relevant "
        "harnesses, including tests, docs and instructions. Do not modify the original plan "
        "file. Do not run git commit.\n"
        + _report_entry(task_id, "implemented", cli_argv)
    )


def build_free_addendum_prompt(prompt: str) -> str:
    return (prompt + "\n\nContinue the interrupted task from the current context. "
            "Apply the additional instructions below without repeating completed work.")


def build_steer_text(text: str) -> str:
    return (
        "The user added this instruction while the task was running. It supplements the "
        "original task and takes precedence in case of conflict. Continue without asking "
        "for confirmation. Complete the original task and report as required.\n\n" + text
    )


REPORT_NOTICE_MARK = "Snow report (required)"


def dev_checkout() -> bool:
    """True when this process runs the source tree via an editable install."""
    try:
        dist = importlib.metadata.distribution("snow-agent")
    except importlib.metadata.PackageNotFoundError:
        return True
    raw = dist.read_text("direct_url.json")
    if not raw:
        return False
    try:
        return bool(json.loads(raw).get("dir_info", {}).get("editable"))
    except json.JSONDecodeError:
        return False


def cli_invocation() -> list[str]:
    """CLI entry referenced inside agent prompts and generated scripts.

    A frozen standalone binary presents itself directly. A released Python
    install presents ``snow-agent``. An editable checkout keeps the
    interpreter-pinned ``python -m snow_agent`` so the report runs this tree.
    """
    if is_frozen():
        return [sys.executable]
    if not dev_checkout() and shutil.which("snow-agent"):
        return ["snow-agent"]
    return [sys.executable or shutil.which("python3") or "python3", "-m", "snow_agent"]


def append_report_notice(prompt: str, task: dict[str, Any], stage: str, _store: Any) -> str:
    """Append the fixed report notice. Never rewrite the caller prompt.

    Preflight pending-commit rounds do not report through ``task report``;
    Snow checks those in Git, so this notice is not added there. The task id
    appears only inside the report command. ``SNOW_TASK_DIR`` stays in the
    agent environment and is not written into this notice.
    """
    if stage == "preflight":
        return prompt
    from .task_policy import is_free_workflow

    task_id = str(task["task_id"])
    cli = shlex.join(cli_invocation())
    quoted = shlex.quote(task_id)
    if is_free_workflow(task.get("workflow")):
        command = f'{cli} task report {quoted} --stage done --summary "<summary>"'
        extra = (
            "When the work is finished, report it and stop. Do not assume a later commit.\n"
            f"Run: {command}\n"
            "A chat reply is not completion. The task reaches a terminal state only after"
            " Snow accepts this report.\n"
        )
    elif stage == "commit":
        command = (
            f"{cli} task report {quoted} --stage committed --evidence-file"
            ' "<evidence.json>"'
        )
        extra = (
            "This is the commit round. Report the commit message with:\n"
            f"Run: {command}\n"
            "A chat reply is not completion. Snow creates the git commit only after it"
            " accepts this report. Do not run git commit yourself.\n"
        )
    else:
        command = f'{cli} task report {quoted} --stage implemented --summary "<summary>"'
        extra = (
            "When implementation is finished, report it before any commit:\n"
            f"Run: {command}\n"
            "A chat reply is not completion. Only a report Snow accepts advances the task.\n"
            "After that report is accepted, follow the existing commit round and let Snow"
            " create the commit. Do not run git commit in this round.\n"
        )
    base = prompt if (not prompt or prompt.endswith("\n")) else prompt + "\n"
    return f"{base}\n{REPORT_NOTICE_MARK}\n{extra}"
