"""Shared projection of original, paired messages for recall and summarization."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from .agent_background import BG_COMPLETED_HEADER_PREFIX, BG_ORPHANED_HEADER_PREFIX
from .agent_tool_params import BUILTIN_TOOLS, canonical_arguments, canonical_tool_name
from .agent_tool_schemas import HISTORY_SCHEMAS
from .agent_tool_text import tool_envelope, tool_result_text
from .model_messages import NeutralMessage, ToolCallPart, ToolResultPart

_SECRET_NAME = (
    r"""(?i)(?:\b[\w-]{0,64}[_-])?(?:api[_-]?key|authorization|password|passwd|"""
    r"""(?:access[_-]?|refresh[_-]?)?token|secret|bearer|cookie)"""
)
_SECRET = re.compile(_SECRET_NAME + r"""["']?\s*[:= ]\s*[^\n]+""")
_CREDENTIAL = re.compile(
    r"(?i)\b(?:sk-|tvly-|gh[pousr]_|github_pat_)[a-z0-9_-]{8,}|(?<=://)[^/\s@]+@"
)
_CONFIG_NAME = (
    r"""models\.ya?ml|(?:buddy_decision|decision_model)\.ya?ml|search\.ya?ml|config\.(?:json|ya?ml)"""
    r"""|\.env(?:\.[^/\\\s"'|;]*)?|id_(?:rsa|ed25519)"""
)
_KEY_SUFFIX = r"\.(?:env|pem|key)"
_KEY_FILE = rf"""[^/\\\s"']+{_KEY_SUFFIX}"""
_CONFIG = re.compile(
    rf"""(?i)(?:^|[/\\\s"'=])(?:{_CONFIG_NAME}|{_KEY_FILE})(?=$|[\s"':;|&),])"""
)
# A bare suffix is ambiguous in inline source. Accept it as a quoted filename,
# assignment, redirection or shell argument (including inside $(...)).
_COMMAND_CONFIG = re.compile(
    rf"""(?i)(?:^|[/\\\s"'=<>|&;])(?:{_CONFIG_NAME})(?=$|[\s"':;|&<>),])"""
    rf"""|[/\\]{_KEY_FILE}(?=$|[\s"':;|&<>),])"""
    rf"""|["'][\w.*?@%+ -]+{_KEY_SUFFIX}["']"""
    rf"""|(?:=|[<>][ \t]*|[\w."'-][ \t]+)[\w.*?@%+-]+{_KEY_SUFFIX}(?=$|[\s"'<>|&;)])"""
)


@dataclass(frozen=True)
class BashStatus:
    exit_code: int
    timed_out: bool
    # Compared locally only. Kept out of the projected text and recall output.
    invocation: tuple[str, str]


@dataclass(frozen=True)
class Evidence:
    text: str
    tools: tuple[str, ...] = ()
    call_index: int | None = None
    bash: tuple[BashStatus, ...] = ()
    successful_tool: bool = False

    def source(self, index: int, role: str) -> dict:
        data = {"message_index": index, "role": role}
        if len(self.tools) == 1:
            data["tool_name"] = self.tools[0]
        elif self.tools:
            data["tool_names"] = self.tools
        if self.call_index is not None:
            data["call_index"] = self.call_index
        return data


@dataclass(frozen=True)
class EvidencePolicy:
    key: str = field(default="", repr=False)
    private_names: tuple[str, ...] = ()
    # Recall, summaries and Buddy context leave for another model, so they also
    # drop credential-like lines. Diagnostics keep tool arguments and results
    # verbatim and mask only the key and known credential prefixes.
    word_list: bool = True

    def redact(self, text: str) -> str:
        if self.word_list:
            text = _SECRET.sub("[redacted]", text)
        text = _CREDENTIAL.sub("[redacted]", text)
        if self.key:
            text = text.replace(self.key, "[redacted]")
        return text

    def redact_data(self, value: Any) -> Any:
        """Mask credentials without breaking structured arguments or result envelopes."""
        if isinstance(value, str):
            if value.startswith(BG_COMPLETED_HEADER_PREFIX):
                header, _, rest = value.partition("\n")
                if self._private_command(rest.partition("\nStatus: ")[0]):
                    return self.redact(header) + "\n[redacted]"
            return self.redact(value)
        if isinstance(value, dict):
            return {
                self.redact(k): "[redacted]"
                if self.word_list and re.fullmatch(_SECRET_NAME, k)
                else self.redact_data(v)
                for k, v in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [self.redact_data(item) for item in value]
        return value

    def _private_name(self, path: str) -> bool:
        return any(
            name
            and re.search(
                r"""(?:^|[/\\\s"'])""" + re.escape(name) + r"""(?=$|[\s"';|])""", path, re.I
            )
            for name in self.private_names
        )

    def _private(self, path: object) -> bool:
        return isinstance(path, str) and bool(_CONFIG.search(path) or self._private_name(path))

    def _private_command(self, command: object) -> bool:
        return isinstance(command, str) and bool(
            _COMMAND_CONFIG.search(command) or self._private_name(command)
        )

    def private_call(self, call: ToolCallPart) -> bool:
        args, _ = canonical_arguments(canonical_tool_name(call.name), call.arguments)
        return self._private_command(args.get("command")) or any(
            self._private(args.get(k)) for k in ("file_path", "path", "workdir")
        )

    def private_result(self, call: ToolCallPart, part: ToolResultPart) -> bool:
        if self.private_call(call):
            return True
        name = canonical_tool_name(call.name)
        # Grep may discover a private file under an otherwise public directory.
        # Inspect stored provenance too, before rendering even a failure envelope.
        if name not in {"Read", "Grep", "Write", "Edit"}:
            return False
        try:
            result = json.loads(part.content)
        except (ValueError, RecursionError):
            return self._private(part.content)
        if not isinstance(result, dict):
            return False
        for section in (result.get("data"), result.get("error")):
            if not isinstance(section, dict):
                continue
            if self._private(section.get("path")) or self._private(section.get("message")):
                return True
            if any(
                isinstance(item, dict) and self._private(item.get("path"))
                for item in section.get("matches") or ()
            ):
                return True
        return False

    def allows_result(self, call: ToolCallPart, part: ToolResultPart) -> bool:
        name = canonical_tool_name(call.name)
        return (
            name in BUILTIN_TOOLS
            and name not in HISTORY_SCHEMAS
            and (not part.name or canonical_tool_name(part.name) == name)
            and not self.private_result(call, part)
        )

    def tool_evidence(self, message, call_index, calls) -> Evidence | None:
        parts, tools, statuses = [], [], []
        successful = False
        for part in message.parts:
            if not isinstance(part, ToolResultPart):
                continue
            call = calls.get(part.call_id)
            if call is None or not self.allows_result(call, part):
                continue
            name = canonical_tool_name(call.name)
            rendered = tool_result_text(name, part.content)
            if part.images:
                missing_labels = [img.label for img in part.images if img.label not in rendered]
                if missing_labels:
                    suffix = " ".join(missing_labels)
                    rendered = f"{rendered} {suffix}" if rendered else suffix
            parts.append(rendered)
            tools.append(name)
            envelope = tool_envelope(part.content) or {}
            data = envelope.get("data")
            if envelope.get("ok") is not True or not isinstance(data, dict):
                continue
            if name in {"Write", "Edit"}:
                successful = True
            if (
                name == "Bash"
                and not data.get("backgrounded")
                and type(data.get("exit_code")) is int
            ):
                args, _ = canonical_arguments(name, call.arguments)
                invocation = (str(args.get("command", "")), str(args.get("workdir", "")))
                status = BashStatus(data["exit_code"], data.get("timed_out") is True, invocation)
                statuses.append(status)
                successful |= status.exit_code == 0 and not status.timed_out
        text = "\n".join(parts)
        if not text:
            return None
        return Evidence(
            self.redact(text), tuple(dict.fromkeys(tools)), call_index, tuple(statuses), successful
        )

    def project(self, messages: Sequence[NeutralMessage], index: int) -> Evidence | None:
        """Never follow paths or replay arguments. IDs are local to the adjacent batch."""
        message = messages[index]
        if message.role not in ("user", "assistant", "tool"):
            return None
        tools = []
        if message.role == "tool":
            call_index = index - 1
            while call_index >= 0 and messages[call_index].role == "tool":
                call_index -= 1
            if call_index < 0 or messages[call_index].role != "assistant":
                return None
            calls = {
                p.call_id: p for p in messages[call_index].parts if isinstance(p, ToolCallPart)
            }
            return self.tool_evidence(message, call_index, calls)
        else:
            text = message.display_text()
            if message.role == "assistant":
                for part in message.parts:
                    if isinstance(part, ToolCallPart):
                        name = canonical_tool_name(part.name)
                        if name in BUILTIN_TOOLS and name not in HISTORY_SCHEMAS:
                            tools.append(name)
                if tools:
                    text = "\n".join(filter(None, (text, ", ".join(tools))))
            elif text.startswith(BG_ORPHANED_HEADER_PREFIX):
                return None
            elif text.startswith(BG_COMPLETED_HEADER_PREFIX):
                header, _, rest = text.partition("\n")
                command, separator, output = rest.partition("\nStatus: ")
                if self._private_command(command):
                    return None
                if separator:
                    text = header + separator + output
                tools.append("Bash")
            elif text.startswith("[Background Subagent Completed:"):
                tools.append("Subagent")
        if not text:
            return None
        return Evidence(self.redact(text), tuple(dict.fromkeys(tools)))
