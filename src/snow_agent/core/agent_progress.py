"""Incremental progress from paired, bounded tool results, outside the request view."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace

from .agent_background import BackgroundDelivery, BackgroundNotification, background_delivery_id
from .agent_progress_state import GOAL_GUIDANCE_PREFIX, ProgressSnapshot
from .agent_result_freshness import bash_kind, literal_argv
from .agent_stall import StallMonitor
from .agent_tool_params import canonical_arguments
from .agent_tool_text import tool_envelope
from .model_messages import NeutralMessage, TextPart, ToolCallPart, ToolResultPart


def _key(*values: object) -> bytes:
    # Only transient equality keys. Neither keys nor their inputs go into diagnostics.
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).digest()


@dataclass(frozen=True)
class _Launch:
    index: int
    check: bytes | None


def _check(args: dict) -> bytes | None:
    argv = literal_argv(args)
    if bash_kind(argv) == "test or check run" or (
        argv[:2] in {("python", "script/run_tests.py"), ("python3", "script/run_tests.py")}
        and not {"--collect-only", "-h", "--help", "--version"}.intersection(argv)
    ):
        return _key(argv, args.get("workdir", "."))
    return None


class TurnProgress:
    """One writer per turn. Publish immutable snapshots only at safe boundaries."""

    def __init__(
        self, start: int = 0, previous: TurnProgress | None = None, *, followup: bool = False
    ):
        self.pending = previous.pending.copy() if previous else {}
        self.stalls = StallMonitor()
        self.seen: dict[bytes, int] = {}
        self.passes: dict[bytes, int] = {}
        self.due: dict[bytes, int] = {}
        self.delta: dict[str, list[int]] = defaultdict(list)
        self.investigated = False
        self._prior_last_advance: int | None = None
        self.snapshot = ProgressSnapshot(start, pending_tools=self._pending_refs())
        if previous and followup:
            self.passes.update(previous.passes)
            self.due.update(previous.due)
            self.snapshot = previous.snapshot
            self.steer(start)

    def _pending_refs(self) -> tuple[int, ...]:
        return tuple(item.index for item in self.pending.values())

    def steer(self, index: int) -> None:
        self.stalls = StallMonitor()
        self.seen.clear()
        self.investigated = False
        self._prior_last_advance = None
        self.snapshot = ProgressSnapshot(
            index, last_change=self.snapshot.last_change, pending_tools=self._pending_refs(),
            checks_due=tuple(self.due.values()), current_passes=tuple(self.passes.values()),
        )

    def _publish(self, **updates) -> ProgressSnapshot:
        prior = self.snapshot
        self._prior_last_advance = prior.last_advance
        step = ProgressSnapshot(
            prior.scope, batch=prior.batch, last_advance=prior.last_advance,
            last_change=prior.last_change, pending_tools=self._pending_refs(),
            checks_due=tuple(self.due.values()), current_passes=tuple(self.passes.values()),
            acceptance=prior.acceptance if "acceptance" not in updates else updates.pop("acceptance"),
            goal_insights=prior.goal_insights,
            **{name: tuple(refs) for name, refs in self.delta.items()}, **updates,
        )
        self.delta.clear()
        if step.changes:
            step = replace(step, last_change=step.changes[-1])
        if refs := step.advance_refs:
            step = replace(step, last_advance=max(refs))
        self.snapshot = step
        return step

    def _observe(
        self, index: int, facts: list, *, evidence=False, failure=False, source=None
    ) -> None:
        """A subset or reordering of earlier facts adds no new evidence."""
        if failure:
            self.delta["failures"].append(index)
        if not facts:
            return
        keys = [_key(fact) for fact in facts]
        if all(key in self.seen for key in keys):
            self.delta["repeated"].append(index)
            self.delta["repeat_sources"].append(self.seen[keys[0]])
            if failure:
                self.delta["repeated_failures"].append(index)
        elif evidence:
            self.delta["new_evidence"].append(index)
            # One representative per batch. Pages of a file or history entry
            # share a source even though their evidence is new.
            self._source = _key(source) if source is not None else keys[0]
        for key in keys:
            self.seen.setdefault(key, index)

    def _bash(self, index: int, data: dict, launch: _Launch) -> None:
        code = data.get("exit_code")
        if type(code) is not int and not data.get("timed_out"):
            return
        failed = code != 0 or bool(data.get("timed_out") or data.get("terminated_by_user"))
        if launch.check is not None:
            self._record_check(index, launch, failed)
            return
        out, err = data.get("stdout"), data.get("stderr")
        self._observe(index, [("output", code, out, err, failed)],
                      evidence=not failed and bool(out or err), failure=failed)

    def _record_check(self, index: int, launch: _Launch, failed: bool) -> None:
        check = launch.check
        assert check is not None
        self.delta["checks_failed" if failed else "checks_passed"].append(index)
        # A run started before an edit cannot verify that edit.
        changes = self.delta.get("changes")
        change = changes[-1] if changes else self.snapshot.last_change
        if change is not None and launch.index <= change:
            if check not in self.passes:
                self.due.setdefault(check, index)
            if failed:
                self.delta["failures"].append(index)
            return
        if failed:
            self.passes.pop(check, None)
            self.due[check] = index
        else:
            self.due.pop(check, None)
            self.passes[check] = index
        # Durations and temporary paths can vary. A change of outcome matters.
        self.seen.pop(_key(("check", check.hex(), not failed)), None)
        self._observe(index, [("check", check.hex(), failed)], failure=failed)

    def _tool(self, index: int, part: ToolResultPart, args: dict) -> None:
        name = part.name
        envelope = tool_envelope(part.content) or {}
        if envelope.get("ok") is False:
            error = envelope.get("error")
            self._observe(index, [(name, error)], failure=True)
            return
        data = envelope.get("data")
        if envelope.get("ok") is not True or not isinstance(data, dict):
            return
        if name in ("Write", "Edit"):
            if data.get("unchanged"):
                self.delta["unchanged"].append(index)
                self._observe(index, [(name, "unchanged", data.get("path"))])
            elif data.get("change") in ("created", "modified"):
                self.delta["changes"].append(index)
                self.due.update(self.passes)
                self.passes.clear()
                self.seen.clear()
            return
        if name == "Bash":
            launch = _Launch(index, _check(args))
            if launch.check is None:
                self.investigated = True
            if data.get("backgrounded"):
                if isinstance(key := data.get("command_id"), str):
                    self.pending[key] = launch
            else:
                self._bash(index, data, launch)
            return
        if name == "Subagent" and data.get("status") == "started":
            self.investigated = True
            if isinstance(key := data.get("run_id"), str):
                self.pending[key] = _Launch(index, None)
            return
        if name in ("Glob", "Grep", "WebSearch", "HistorySearch"):
            if name != "HistorySearch":
                self.investigated = True
            hits = {
                "Glob": data.get("paths"), "Grep": data.get("files") or data.get("matches"),
                "WebSearch": data.get("results"), "HistorySearch": data.get("hits"),
            }[name]
            if isinstance(hits, list):
                if not hits:
                    self.delta["empty_searches"].append(index)
                self._observe(index, [(name, hit) for hit in hits] or [(name, "empty")],
                              evidence=bool(hits),
                              source=name if name == "HistorySearch" else None)
            return
        if name == "Read" and isinstance(rows := data.get("lines"), list):
            self.investigated = True
            self._observe(index, [(name, data.get("path"), row) for row in rows]
                          or [(name, data.get("path"), "empty")], evidence=bool(rows),
                          source=(name, data.get("path")))
        elif name == "HistoryRead" and data.get("text"):
            source = (name, data.get("message_index"))
            self._observe(index, [(*source, data.get("offset"), data["text"])],
                          evidence=True, source=source)
        elif name in ("WebFetch", "Subagent", "AskUserQuestion", "SubmitPlan"):
            if name in ("WebFetch", "Subagent"):
                self.investigated = True
            value = {
                "WebFetch": data.get("text"), "Subagent": data.get("reply"),
                "AskUserQuestion": data.get("answers"), "SubmitPlan": data.get("decision"),
            }[name]
            if value:
                self._observe(index, [(name, value)], evidence=True)

    def record_step(
        self, index: int, assistant: NeutralMessage, results: Sequence[NeutralMessage],
    ) -> tuple[ProgressSnapshot, bool]:
        """Consume paired results and publish the pre-judgment snapshot."""
        self._source = None
        interactive = False
        calls = {p.call_id: p for p in assistant.parts if isinstance(p, ToolCallPart)}
        for ref, msg in enumerate(results, index + 1):
            for part in msg.parts:
                if isinstance(part, ToolResultPart):
                    call = calls.get(part.call_id)
                    args = {}
                    if call and call.name == part.name == "Bash":
                        args, _ = canonical_arguments("Bash", call.arguments)
                    self._tool(ref, part, args)
                    if part.name in ("AskUserQuestion", "SubmitPlan"):
                        interactive |= ref in self.delta.get("new_evidence", ())
        if results:
            self.snapshot = replace(self.snapshot, batch=self.snapshot.batch + 1)
        answered = not results and not calls and any(
            isinstance(p, TextPart) and p.text.strip() for p in assistant.parts
        )
        step = self._publish(answer=index if answered else None)
        return step, interactive

    def apply_goal_judgment(
        self,
        step: ProgressSnapshot,
        *,
        acceptance: str,
        goal_relation: str | None = None,
        new_insights: int = 0,
        off_goal_refs: tuple[int, ...] | None = None,
    ) -> ProgressSnapshot:
        """Fold a goal-relative judgment into ``step`` and update ``self.snapshot``."""
        off_goal = (
            step.new_evidence
            if off_goal_refs is None and goal_relation == "unrelated"
            else (off_goal_refs or ())
        )
        insights = step.goal_insights + max(0, new_insights)
        if goal_relation == "hypothesis_eliminated" and new_insights <= 0:
            insights += 1
        updated = replace(
            step,
            acceptance=acceptance,
            goal_relation=goal_relation,
            off_goal_evidence=off_goal,
            goal_insights=insights,
        )
        refs = updated.advance_refs
        if refs:
            last_advance = max(refs)
        elif goal_relation == "hypothesis_eliminated":
            last_advance = updated.answer if updated.answer is not None else self._prior_last_advance
            if updated.new_evidence:
                last_advance = max(updated.new_evidence)
            elif updated.empty_searches:
                last_advance = max(updated.empty_searches)
        else:
            last_advance = self._prior_last_advance
        updated = replace(updated, last_advance=last_advance)
        self.snapshot = updated
        return updated

    def finish_step(
        self,
        step: ProgressSnapshot,
        metrics,
        *,
        has_results: bool,
        interactive: bool,
    ) -> ProgressSnapshot:
        """Update stall monitoring using the final (possibly goal-judged) snapshot."""
        verified = set(step.checks_passed) & step.advance_refs
        if not has_results or step.changes or interactive or verified:
            self.stalls = StallMonitor()
        else:
            self.stalls.observe(step, self._source, metrics)
        return step

    def step(
        self, index: int, assistant: NeutralMessage, results: Sequence[NeutralMessage],
    ) -> ProgressSnapshot:
        """Consume each paired result once. Never inspect a thinking or raw argument part."""
        step, interactive = self.record_step(index, assistant, results)
        return self.finish_step(
            step, assistant.request_metrics, has_results=bool(results), interactive=interactive
        )

    def deliver(self, index: int, item: BackgroundDelivery) -> ProgressSnapshot:
        launch = self.pending.pop(background_delivery_id(item), None)
        self.delta["deliveries"].append(index)
        if isinstance(item, BackgroundNotification):
            self._bash(index, vars(item), launch or _Launch(index, None))
        elif item.status != "completed":
            self._observe(index, [("Subagent", item.result.get("error"))], failure=True)
        else:
            reply = item.result.get("data", {}).get("reply")
            if reply:
                self._observe(index, [("Subagent", reply)], evidence=True)
        step = self._publish(delivery_for=launch.index if launch else None)
        self._delivery(step)
        return step

    def _delivery(self, step: ProgressSnapshot) -> None:
        if step.advanced:
            self.stalls = StallMonitor()
        elif self.stalls.stop and not self.stalls.delivery_grace:
            # Allow even a silent or failed completion to reach the model once.
            self.stalls.delivery_grace = True
            self.stalls.stop = None

    def close_on_restart(self) -> ProgressSnapshot:
        """A persisted launch is not a running process in the new session."""
        refs = self._pending_refs()
        for item in self.pending.values():
            if item.check is not None:
                self.due[item.check] = item.index
                self.passes.pop(item.check, None)
        self.pending.clear()
        return self._publish(closed_tools=refs)

    def resume(self, messages: Sequence[NeutralMessage]) -> None:
        """Rebuild transient comparisons from the saved turn delta, without running tools."""
        start = self.snapshot.scope
        for pos, msg in enumerate(messages):
            index = start + pos
            if msg.role == "assistant":
                end = pos + 1
                while end < len(messages) and messages[end].role == "tool":
                    end += 1
                paired = messages[pos + 1:end]
                step, interactive = self.record_step(index, msg, paired)
                saved = msg.progress
                if saved is not None and (
                    saved.acceptance != "unknown"
                    or saved.goal_relation is not None
                    or saved.off_goal_evidence
                    or saved.goal_insights
                ):
                    delta = max(0, saved.goal_insights - step.goal_insights)
                    step = self.apply_goal_judgment(
                        step,
                        acceptance=saved.acceptance,
                        goal_relation=saved.goal_relation,
                        new_insights=delta,
                        off_goal_refs=saved.off_goal_evidence,
                    )
                self.finish_step(
                    step, msg.request_metrics, has_results=bool(paired), interactive=interactive
                )
            elif msg.role == "user":
                if msg["content"].startswith(GOAL_GUIDANCE_PREFIX):
                    continue
                saved = msg.progress
                if saved and saved.closed_tools:
                    self.close_on_restart()
                    continue
                if not saved or not saved.deliveries:
                    self.steer(index)
                    continue
                # Only actual host deliveries carry metadata. User text is never parsed.
                for key, launch in list(self.pending.items()):
                    if launch.index == saved.delivery_for:
                        del self.pending[key]
                        if launch.check is not None:
                            failed = index in saved.checks_failed
                            if saved.checks_failed or saved.checks_passed:
                                self._record_check(index, launch, failed)
                                self.delta.clear()
                self.snapshot = saved
                self._delivery(saved)
