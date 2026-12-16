"""Handlers for the task-level evaluation baseline."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..core import services
from ..core.errors import SnowError
from ..core.util import parse_duration, parse_int
from .parser import ParsedInvocation
from .render import emit_json, success_envelope


def _yn(value: str | None, flag: str) -> bool:
    if value not in ("yes", "no"):
        raise SnowError(
            "invalid_option_value",
            f"{flag} must be yes or no, got {value!r}.",
            next_steps=(f"Pass {flag} yes or {flag} no.",),
        )
    return value == "yes"


def _load(path: str) -> dict[str, Any]:
    try:
        record = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as err:
        raise SnowError(
            "eval_record_unreadable",
            f"Cannot read checklist record {path}.",
            next_steps=("Pass the JSON file written by eval run.",),
        ) from err
    if not isinstance(record, dict):
        raise SnowError(
            "eval_record_unreadable",
            f"Checklist record {path} is not an object.",
            next_steps=("Pass the JSON file written by eval run.",),
        )
    return record


def _cmd_eval_run(parsed: ParsedInvocation) -> int:
    repeats = parse_int(parsed.options.get("--repeats"), default=3, name="--repeats")
    timeout = int(parse_duration(str(parsed.options.get("--timeout") or "45m")))
    record = services.eval_run_checklist(
        model_id=str(parsed.options["--model"]),
        thinking=str(parsed.options["--reasoning"]),
        config_path=parsed.options.get("--config"),
        tasks_root=parsed.options.get("--tasks"),
        repeats=repeats,
        timeout_seconds=timeout,
        output=str(parsed.options["--output"]),
        name=parsed.options.get("--name"),
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope({
            "output": record["output"],
            "manifest": record["manifest"],
            "snow_revision": record["snow_revision"],
            "runs": record["runs"],
        }))
        return 0
    print(f"Wrote {record['output']}")
    print(
        f"  tasks: {len({run['task_id'] for run in record['runs']})}"
        f"  runs: {len(record['runs'])}"
        f"  model: {record['manifest']['model_id']}"
        f"  thinking: {record['manifest']['thinking']}"
    )
    return 0


def _cmd_eval_score(parsed: ParsedInvocation) -> int:
    path = str(parsed.arguments["RECORD"])
    record = _load(path)
    if parsed.options.get("--evidence") not in ("complete", "incomplete"):
        raise SnowError(
            "invalid_option_value",
            "--evidence must be complete or incomplete.",
            next_steps=("Pass --evidence complete or --evidence incomplete.",),
        )
    saw = parsed.options.get("--saw-cause")
    repeat = parse_int(parsed.options.get("--repeat"), default=0, name="--repeat")
    updated = services.eval_apply_score(
        record,
        task_id=str(parsed.options["--task"]),
        repeat=repeat,
        root_cause_correct=_yn(parsed.options.get("--root-cause"), "--root-cause"),
        evidence_complete=parsed.options.get("--evidence") == "complete",
        needs_nudge=_yn(parsed.options.get("--nudge"), "--nudge"),
        saw_root_cause=None if saw is None else _yn(saw, "--saw-cause"),
    )
    Path(path).write_text(json.dumps(updated, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    matched = next(
        run for run in updated["runs"]
        if run["task_id"] == parsed.options["--task"] and run["repeat"] == repeat
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope({
            "output": path,
            "task_id": matched["task_id"],
            "repeat": matched["repeat"],
            "label": matched["label"],
        }))
        return 0
    print(f"{matched['task_id']} #{matched['repeat']}: {matched['label']}")
    return 0


def _cmd_eval_report(parsed: ParsedInvocation) -> int:
    left = _load(str(parsed.arguments["LEFT"]))
    right = _load(str(parsed.arguments["RIGHT"]))
    left.setdefault("name", Path(str(parsed.arguments["LEFT"])).stem)
    right.setdefault("name", Path(str(parsed.arguments["RIGHT"])).stem)
    report = services.eval_compare_records(left, right)
    if parsed.options.get("--json"):
        emit_json(success_envelope(report))
        return 0
    if not report["compared"]:
        print(f"stopped: {report['reason']} ({', '.join(report['mismatches'])})")
        return 0
    if report["verdict"] is None:
        print(f"no verdict: {report['reason']}")
    else:
        worse = report["verdict"]["worse"]
        print("tie" if worse is None else f"worse: {worse}")
        if report["ranking"]:
            print("ranking: " + " > ".join(report["ranking"]))
    for name, item in report["consumption"].items():
        print(
            f"  {name}: wall {item['wall_ms_sum']}ms"
            f"  known tokens {item['known_tokens_sum']}"
            f"  unknown {item['unknown_token_runs']}"
        )
    return 0


HANDLERS: dict[tuple[str, ...], Callable[[ParsedInvocation], int]] = {
    ("eval", "run"): _cmd_eval_run,
    ("eval", "score"): _cmd_eval_score,
    ("eval", "report"): _cmd_eval_report,
}
