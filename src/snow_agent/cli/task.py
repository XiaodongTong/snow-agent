"""CLI handlers for the ``task`` command family: list, show and the task
lifecycle operations."""

from __future__ import annotations

from collections.abc import Callable

from ..core import services
from ..core.errors import SnowError
from .parser import ParsedInvocation
from .render import emit_json, success_envelope
from .task_view import (
    format_task_plan,
    format_task_time,
    paint,
    task_card_lines,
    task_list_header_lines,
    task_list_palette,
)


def _cmd_task_list(parsed: ParsedInvocation) -> int:
    limit_raw = parsed.options.get("--limit")
    limit = _task_limit_value(limit_raw)
    view = str(parsed.options.get("--type", "queue"))
    result = services.list_delegations(
        host=str(parsed.options.get("--host", "local")),
        cwd=parsed.options.get("--cwd"),
        limit=limit,
        cursor=parsed.options.get("--cursor"),
        view=view,
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    tasks = result["tasks"]
    pagination = result.get("pagination") or {}
    if not tasks:
        print("No tasks on this page.")
        print("  next: snow-agent delegate submit --cwd PATH --agent AGENT --file PLAN.md")
        if view != "queue":
            print("  next: snow-agent task list for the execution queue")
        else:
            print("  next: snow-agent task list --type history for history, including failures")
        return 0
    palette = task_list_palette()
    for line in task_list_header_lines(view, tasks, palette):
        print(line)
    # Cards separate with one blank line: header rule/card, card/card, card/next.
    for position, task in enumerate(tasks, start=1):
        # The ordinal is display-only: it counts this page's output order and
        # is regenerated on every listing; the task id stays the identity.
        print()
        for line in task_card_lines(task, position, palette):
            print(line)
    if view == "failed":
        print("\n  next: snow-agent task show TASK_ID / snow-agent task resume TASK_ID")
    if pagination.get("next_cursor"):
        command = _next_list_command(parsed, pagination["next_cursor"])
        print()
        print(f"  {paint(palette, 'dim', 'next:')} {command}")
    return 0


def _task_limit_value(raw: str | bool | None) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(raw)
    except ValueError as err:
        raise SnowError(
            "invalid_option_value",
            f"The --limit value must be a number between 1 and 20, got {raw!r}.",
            next_steps=("Pick a page size between 1 and 20 tasks.",),
        ) from err


def _next_list_command(parsed: ParsedInvocation, cursor: str) -> str:
    """The full next-page command, keeping this request's filter conditions."""
    words = ["snow-agent", "task", "list", "--cursor", cursor]
    if parsed.options.get("--cwd"):
        words += ["--cwd", str(parsed.options["--cwd"])]
    if parsed.options.get("--host", "local") != "local":
        words += ["--host", str(parsed.options["--host"])]
    if parsed.options.get("--type", "queue") != "queue":
        words += ["--type", str(parsed.options["--type"])]
    return " ".join(words)


def _cmd_task_show(parsed: ParsedInvocation) -> int:
    task = services.show_delegation(
        parsed.arguments["TASK_ID"], host=str(parsed.options.get("--host", "local"))
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope({"task": task}))
        return 0
    print(f"task: {task['task_id']}")
    print(f"title: {task.get('title') or '--'}")
    print(f"project: {task['project']}")
    print(f"agent: {task['agent']}  workflow: {task['workflow']}")
    print(f"state: {task['state']}  stage: {task['stage']}")
    print(
        f"start: {format_task_time(task.get('started_at'))}"
        f"  end: {format_task_time(task.get('terminal_at'))}"
    )
    print(f"plan: {format_task_plan(task)}")
    addenda = task.get("addenda") or {}
    if addenda.get("count"):
        print(f"addenda: {addenda['count']} total, {addenda['pending']} pending")
    print(f"queue_position: {task.get('queue_position')}")
    if task.get("archived"):
        print(f"archived: true  location: {task.get('archive_path')}")
    retry = task.get("retry")
    if retry and (retry.get("attempts_used") or retry.get("next_attempt_at")):
        print(
            f"retry: attempt {retry.get('attempts_used')} of"
            f" {retry.get('max_attempts')}"
            + (f"  next at {retry['next_attempt_at']}" if retry.get("next_attempt_at") else "")
        )
    if task.get("model_selection_request"):
        selection = task["model_selection_request"]
        bits = []
        if selection.get("provider"):
            bits.append(selection["provider"])
        if selection.get("model"):
            bits.append(selection["model"])
        label = "/".join(bits) or "(agent default)"
        if selection.get("reasoning"):
            label += f" reasoning={selection['reasoning']}"
        if selection.get("fast"):
            label += " fast"
        print(f"model_selection_request: {label}")
    if task.get("model_selection"):
        selection = task["model_selection"]
        plan = selection.get("plan")
        plan_part = f" plan={plan}" if plan else ""
        print(f"model: {selection.get('source_provider')}/{selection.get('model')}"
              f"{plan_part}"
              f" reasoning={selection.get('reasoning')}"
              f" start_plan={selection.get('start_status', 'unknown')}")
    cred = task.get("credential_recovery")
    if cred:
        bits = []
        if cred.get("latest_credential_expires_at"):
            bits.append(f"expires_at={cred['latest_credential_expires_at']}")
        if cred.get("count"):
            bits.append(f"recoveries={cred['count']}")
        if bits:
            print("credential: " + "  ".join(bits))
    if task.get("blocked_by"):
        print(f"blocked_by: {task['blocked_by']}")
    if task.get("session"):
        print(f"session: {task['session']['id']} (view: {task['session']['native_viewer']})")
    if task.get("plan_adjustments"):
        print(f"plan_adjustments: {task['plan_adjustments'].get('file')}"
              f" (no_change: {task['plan_adjustments'].get('no_change')})")
    for run in task.get("validation") or []:
        status = run.get("status", "recorded")
        print(f"validation: {' '.join(run.get('argv') or [])} -> {status}")
    for commit in task.get("preflight_commits") or []:
        print(
            f"preflight_commit: {commit['repo']}  {commit['parent'][:8]} -> {commit['head'][:8]}"
        )
    for commit in task.get("commits") or []:
        if commit.get("no_change"):
            print(f"commit: {commit['repo']}  no change")
        else:
            print(f"commit: {commit['repo']}  {commit['parent'][:8]} -> {commit['head'][:8]}")
    for item in task.get("delivery") or []:
        landed = item.get("landed_head")
        landed_text = "not landed" if not landed else landed[:8]
        if item.get("no_change"):
            landed_text = "no change"
        line = f"delivery: {item.get('branch')}  {item.get('repo')}  {landed_text}"
        if item.get("pending_reason"):
            line += f"  pending: {item['pending_reason']}"
        print(line)
    for patch in task.get("saved_changes") or []:
        print(f"saved_change: {patch}")
    if task.get("error"):
        print(f"error: {task['error'].get('code')}")
    occupied = task.get("workspace_occupied")
    if occupied:
        holder = occupied.get("holder") or {}
        print(f"workspace_occupied: {occupied.get('workspace')}")
        print(
            f"  held by another snow-agent config directory: {holder.get('config_dir')}"
            f" (daemon pid {holder.get('daemon_pid')}, task {holder.get('task_id')})"
        )
    for step in task.get("next_steps") or []:
        print(f"  next: {step}")
    return 0


def _cmd_task_cancel(parsed: ParsedInvocation) -> int:
    result = services.cancel_delegation(
        parsed.arguments["TASK_ID"], host=str(parsed.options.get("--host", "local"))
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    if result.get("archived"):
        print(f"Archived task {result['task_id']} is {result.get('state')}.")
        return 0
    if result.get("delivery_kept"):
        print(f"Task {result['task_id']} kept its landed commits and stays blocked.")
        print(f"  {result.get('note', '')}")
        return 0
    if result.get("cancelled_now"):
        previous = result.get("previous_state")
        note = f" (previously {previous})" if previous and previous != "queued" else ""
        print(f"Task {result['task_id']} cancelled{note}.")
    else:
        print(f"Cancellation request recorded for task {result['task_id']}.")
        print(f"  {result.get('note', '')}")
    return 0


def _cmd_task_append(parsed: ParsedInvocation) -> int:
    result = services.append_delegation(
        parsed.arguments["TASK_ID"], message=str(parsed.options["--message"]),
        host=str(parsed.options.get("--host", "local")),
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    task_id = result["task_id"]
    print(f"Appended instruction #{result['seq']} to task {task_id} "
          f"({result['state']}, {result['stage']}).")
    hints = {
        "immediate": "The running round picks it up now.",
        "next_round": "It is included when the next round starts.",
        "after_resume": f"It is included after 'snow-agent task resume {task_id}'.",
    }
    print("  " + hints[result["delivery"]])
    return 0


def _cmd_task_pause(parsed: ParsedInvocation) -> int:
    result = services.pause_delegation(
        parsed.arguments["TASK_ID"], host=str(parsed.options.get("--host", "local"))
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    if result.get("delivery_kept"):
        print(f"Task {result['task_id']} kept its landed commits and stays blocked.")
        print(f"  {result.get('note', '')}")
        return 0
    if result.get("paused_now"):
        print(f"Task {result['task_id']} paused; it no longer holds its project queue.")
        print(f"  next: snow-agent task resume {result['task_id']}")
    else:
        print(f"Pause request recorded for task {result['task_id']}.")
        print(f"  {result.get('note', '')}")
    return 0


def _cmd_task_delete(parsed: ParsedInvocation) -> int:
    result = services.delete_delegation(
        parsed.arguments["TASK_ID"], host=str(parsed.options.get("--host", "local"))
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    if result.get("deleted"):
        print(f"Task {result['task_id']} deleted (workspace and git commits kept).")
    else:
        print(f"Task {result['task_id']} was already deleted.")
    return 0


def _cmd_task_resume(parsed: ParsedInvocation) -> int:
    result = services.resume_delegation(
        parsed.arguments["TASK_ID"],
        host=str(parsed.options.get("--host", "local")),
        deliver_from=parsed.options.get("--deliver-from") or None,
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    print(f"Task {result['task_id']} requeued at stage {result.get('stage')}"
          " (queued behind currently waiting tasks).")
    return 0


def _cmd_task_report(parsed: ParsedInvocation) -> int:
    evidence = parsed.options.get("--evidence-file")
    summary = parsed.options.get("--summary")
    result = services.report_stage(
        parsed.arguments["TASK_ID"],
        str(parsed.options["--stage"]),
        None if not isinstance(evidence, str) else evidence,
        summary=None if not isinstance(summary, str) else summary,
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    status = result.get("status")
    if status == "already_completed":
        print(f"Task {result.get('task_id')} is already completed.")
        return 0
    if status == "already_terminal":
        print(f"Task {result.get('task_id')} is already {result.get('state')}.")
        return 0
    print(f"Report accepted: {result.get('stage')} (receipt {result.get('receipt_id')}).")
    return 0

HANDLERS: dict[tuple[str, ...], Callable[[ParsedInvocation], int]] = {
    ("task", "list"): _cmd_task_list,
    ("task", "show"): _cmd_task_show,
    ("task", "cancel"): _cmd_task_cancel,
    ("task", "append"): _cmd_task_append,
    ("task", "pause"): _cmd_task_pause,
    ("task", "delete"): _cmd_task_delete,
    ("task", "resume"): _cmd_task_resume,
    ("task", "report"): _cmd_task_report,
}
