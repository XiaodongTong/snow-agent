"""Deterministic, request-only excerpts of consumed tool results."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

from .agent_evidence import EvidencePolicy
from .agent_result_freshness import OBSERVED_TOOLS, Freshness, Observation, StaleResult
from .agent_tool_params import canonical_arguments
from .agent_tool_text import tool_envelope, tool_result_text
from .agent_usage import estimate_text_tokens
from .model_messages import NeutralMessage, ToolCallPart, ToolResultPart
from .web_search import DEFAULT_SEARCH_RESULTS

MIN_RESULT_SAVING = 32
_REPEATED = frozenset({"Read", "Glob", "Grep"})
_TOOLS = OBSERVED_TOOLS | {"WebFetch"}
_ERROR = re.compile(
    r"\b(?:error\w*|fail\w*|fatal|panic|traceback|assert\w*|exception\w*|"
    r"denied|timeout|timed out|segfault|not found|aborted|enoent|eacces)\b|错误|失败|异常",
    re.I,
)


@dataclass(frozen=True)
class Excerpt:
    details: str
    body: str


def _clip(text: str, size: int) -> str:
    return text if len(text) <= size else text[:size] + " [excerpt clipped]"


def _samples(items: Sequence, edge: int = 3) -> Sequence:
    return items if len(items) <= edge * 2 else (*items[:edge], *items[-edge:])


def _read(data: dict) -> Excerpt | None:
    path, start, lines = data.get("path"), data.get("start_line"), data.get("lines")
    if not isinstance(path, str) or type(start) is not int or not isinstance(lines, list):
        return None
    if not lines or any(
        not isinstance(item, dict)
        or type(item.get("line")) is not int
        or not isinstance(item.get("text"), str)
        for item in lines
    ):
        return None
    details = f"Read file {path}, lines {start}-{lines[-1]['line']}"
    if type(data.get("total_lines")) is int:
        details += f" of {data['total_lines']}"
    if type(data.get("next")) is int:
        details += f". Continue reading with offset: {data['next']}"
    body = "\n".join(f"{item['line']}: {_clip(item['text'], 180)}" for item in _samples(lines))
    return Excerpt(details, body)


def _listing(name: str, data: dict) -> Excerpt | None:
    files = data.get("paths") if name == "Glob" else data.get("files")
    matches = data.get("matches") if name == "Grep" else None
    if isinstance(files, list) and files:
        if not all(isinstance(path, str) for path in files):
            return None
        kind, count = "paths", len(files)
        lines = _samples(files)
    elif isinstance(matches, list) and matches:
        if not all(
            isinstance(item, dict)
            and isinstance(item.get("path"), str)
            and type(item.get("line")) is int
            and isinstance(item.get("text"), str)
            for item in matches
        ):
            return None
        kind, count = "matches", len(matches)
        lines = [
            f"{item['path']}:{item['line']}: {_clip(item['text'], 180)}"
            for item in _samples(matches)
        ]
    else:
        return None
    details = f"{name} returned {count} {kind}"
    total = data.get("total")
    if type(total) is int and total >= count:
        details += f" of {total} total"
    elif data.get("truncated"):
        details += " in this page (total unavailable)"
    return Excerpt(details, "\n".join(lines))


def _stream(text: str) -> str | None:
    if len(text) <= 420:
        return text
    lines = text.splitlines()
    errors = [i for i, line in enumerate(lines) if _ERROR.search(line)]
    if len(errors) > 8 or any(len(lines[i]) > 420 for i in errors):
        return None
    chosen = sorted(
        {*range(min(2, len(lines))), *errors, *range(max(0, len(lines) - 2), len(lines))}
    )
    pieces = []
    last = -1
    for i in chosen:
        if i > last + 1:
            pieces.append("[intervening output omitted]")
        line = lines[i]
        if len(line) > 420:
            line = line[:200] + " [line excerpt clipped] " + line[-200:]
        pieces.append(line)
        last = i
    return "\n".join(pieces)


def _bash(data: dict) -> Excerpt | None:
    code = data.get("exit_code")
    out, err = data.get("stdout", ""), data.get("stderr", "")
    if (
        data.get("backgrounded")
        or type(code) is not int
        or not all(isinstance(stream, str) for stream in (out, err))
    ):
        return None
    details = f"Bash exit code: {code}"
    if code < 0:
        details += f" (killed by signal {-code})"
    if data.get("timed_out"):
        details += ". Command timed out and was terminated."
    stdout, stderr = _stream(out), _stream(err)
    if stdout is None or stderr is None:
        return None
    if (code or data.get("timed_out")) and not (out or err):
        return Excerpt(details, "(no output)")
    return Excerpt(details, f"[stdout]\n{stdout}\n[stderr]\n{stderr}")


def _web(data: dict) -> Excerpt | None:
    url, body = data.get("url"), data.get("text")
    if not isinstance(url, str) or not isinstance(body, str):
        return None
    details = f"Fetched {url}"
    if isinstance(data.get("title"), str) and data["title"].strip():
        details += f" (title: {' '.join(data['title'].split())})"
    if isinstance(data.get("saved_path"), str) and data["saved_path"]:
        details += f"\nOriginal output truncated. Full content saved to: {data['saved_path']}"
    if type(data.get("next")) is int:
        details += f"\nContinue reading with the Read tool at offset: {data['next']}"
    return Excerpt(details, _clip(body, 420))


def _excerpt(name: str, data: dict) -> Excerpt | None:
    if name == "Read":
        return _read(data)
    if name == "Bash":
        return _bash(data)
    if name == "WebFetch":
        return _web(data)
    if name == "WebSearch":
        return None
    return _listing(name, data)


def _fingerprint(name: str, arguments: dict, envelope: dict) -> bytes:
    # Include the entire stored page and status, even fields not printed by the renderer.
    data = json.dumps((name, arguments, envelope), sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(data.encode("ascii")).digest()


def _web_duplicate(args: dict, data: dict) -> tuple[bytes, Excerpt] | None:
    query, provider, hits = data.get("query"), data.get("provider"), data.get("results")
    if (
        not isinstance(args.get("query"), str)
        or args["query"].strip() != query
        or not isinstance(provider, str)
        or not isinstance(hits, list)
        or any(not isinstance(hit, dict) or not isinstance(hit.get("url"), str) for hit in hits)
        or data.get("truncated")
    ):
        return None
    limits = {**args, "query": query, "limit": args.get("limit", DEFAULT_SEARCH_RESULTS)}
    details = f"WebSearch returned {len(hits)} results via {provider}."
    if data.get("fell_back"):
        details += " The provider was reached via fallback."
    return _fingerprint("WebSearch", limits, {"results": hits}), Excerpt(details, "")


def _read_image_details(data: dict) -> str | None:
    path = data.get("path")
    if data.get("media_type") != "image/png" or "lines" in data or not isinstance(path, str):
        return None
    meta: list[str] = []
    width, height, size = data.get("width"), data.get("height"), data.get("bytes")
    if type(width) is int and type(height) is int:
        meta.append(f"{width}x{height}")
    meta.append("image/png")
    if type(size) is int:
        meta.append(f"{size} bytes")
    details = f"Read image {path} ({', '.join(meta)})"
    label = data.get("image")
    if isinstance(label, str) and label:
        details += f" {label}"
    return details


def _details(name: str, data: dict, excerpt: Excerpt | None) -> str:
    if excerpt is not None:
        return excerpt.details
    if name == "Read":
        image_details = _read_image_details(data)
        if image_details is not None:
            return image_details
        return f"Read file {data.get('path')}"
    return f"{name} result"


def _stale_notes(
    stale: StaleResult,
    excerpt: Excerpt | None,
    recall: bool,
) -> list[str] | None:
    if stale.retained is None and (excerpt is None or not _ERROR.search(excerpt.body)):
        return None  # No reliable excerpt of the earlier failure.
    if not recall and not stale.retained and stale.representative is None:
        return None  # A replacement with only a change fact would lose evidence.
    notes = list(stale.facts)
    if stale.retained:
        notes.append(stale.retained)
    elif stale.retained is None and excerpt is not None:
        notes.extend(("Earlier diagnostics (selected):", excerpt.body))
    return notes


def compact_results(
    messages: Sequence[NeutralMessage],
    covered: int,
    cuts: Sequence[int],
    policy: EvidencePolicy,
    recall: bool,
    cancelled: Callable[[], bool],
) -> dict[int, NeutralMessage]:
    """Return sparse replacements keyed by original message number."""
    if not cuts:
        return {}
    newest_step = next(
        (
            index
            for index in range(len(messages) - 1, -1, -1)
            if messages[index].role == "assistant"
        ),
        covered,
    )
    paired = []
    calls: dict[str, ToolCallPart] = {}
    for index in range(covered, len(messages)):
        if cancelled():
            return {}
        message = messages[index]
        if message.role != "tool":
            calls = {part.call_id: part for part in message.parts if isinstance(part, ToolCallPart)}
        elif len(message.parts) == 1:
            part = message.parts[0]
            if isinstance(part, ToolResultPart) and part.name in _TOOLS:
                call = calls.get(part.call_id)
                if call is not None and call.name == part.name:
                    paired.append((index, call, part))

    result: dict[int, NeutralMessage] = {}
    representatives: dict[bytes, int] = {}
    freshness = Freshness(cancelled)
    for index, call, part in reversed(paired):
        if cancelled():
            return {}
        envelope = tool_envelope(part.content)
        if envelope is None or envelope.get("truncated"):
            continue
        try:
            if call.arguments is None or not policy.allows_result(call, part):
                continue
            if envelope.get("ok") is not True:
                freshness.missing(index, part.name, envelope.get("error"))
                continue
            data = envelope.get("data")
            if not isinstance(data, dict):
                continue
            args, _ = canonical_arguments(part.name, call.arguments)
            original = tool_result_text(part.name, part.content)
            # Excerpts must come from content already visible to the model.
            if original.endswith("\n[Output truncated]"):
                continue
            stale = freshness.inspect(Observation(index, part.name, args, data))
            if part.name in {"Edit", "Write"}:
                continue  # These results are evidence, never replacement candidates.
            image_tokens = sum(image.estimated_tokens for image in part.images)
            tokens = estimate_text_tokens(original) + image_tokens
            web = _web_duplicate(args, data) if part.name == "WebSearch" else None
            if web is not None:
                fingerprint, excerpt = web
            else:
                excerpt = _excerpt(part.name, data) if tokens >= 200 or stale else None
                fingerprint = (
                    _fingerprint(part.name, args, envelope)
                    if recall
                    and not part.images
                    and excerpt is not None
                    and not stale
                    and part.name in _REPEATED
                    else None
                )
        except (TypeError, ValueError, RecursionError, OverflowError, re.error):
            continue
        representative = representatives.get(fingerprint) if fingerprint is not None else None
        if fingerprint is not None and representative is None:
            representatives[fingerprint] = index
        if index >= newest_step:
            continue
        notes = [_details(part.name, data, excerpt)]
        if data.get("truncated"):
            notes.append("Original result incomplete or truncated.")
        notes.extend(str(note) for note in (data.get("note"), envelope.get("note")) if note)
        if part.images:
            if stale is not None:
                notes.extend(stale.facts)
            notes.append("Image payload omitted from compacted view; re-read path if needed.")
        elif stale is not None:
            stale_notes = _stale_notes(stale, excerpt, recall)
            if stale_notes is None:
                continue
            notes.extend(stale_notes)
            representative = stale.representative
        elif representative is not None:
            kind = "search" if part.name == "WebSearch" else "page"
            notes.append(
                f"Duplicate {kind} details omitted. Same result as [msg:{representative}]."
            )
        elif tokens >= 200 and excerpt is not None and excerpt.body:
            notes += ["Selected excerpts (other details omitted):", excerpt.body]
        else:
            continue
        if recall:
            notes.append(f"Original evidence: HistoryRead(message_index={index}).")
        text = policy.redact(
            f"[Snow compacted {part.name} result, msg:{index}]\n" + "\n".join(notes)
        )
        if tokens - estimate_text_tokens(text) >= MIN_RESULT_SAVING:
            result[index] = replace(
                messages[index], parts=(replace(part, request_text=text, images=()),)
            )
            if representative is not None:
                result.pop(representative, None)  # Keep the referenced record whole.
    return {} if cancelled() else result
