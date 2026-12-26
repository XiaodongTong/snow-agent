"""Decide whether a completed model stream advances the current agent step."""

from __future__ import annotations

from typing import Any

from .errors import SnowError
from .model_messages import (
    NeutralMessage,
    StreamDone,
    neutral_user_message,
    normalize_neutral_message,
)

_CONTINUATIONS = (
    "The last response reached the output limit without an answer or tool call. "
    "Continue from the existing results. Keep reasoning brief and give the answer "
    "or make the next tool call now.",
    "The output limit was reached again. Continue with just the next necessary "
    "tool call or a concise answer. Do not repeat completed work.",
)


class ResponseContinuation:
    """Keep the continuation prompt out of stored history and tool pairing."""

    def __init__(self) -> None:
        self._used = 0

    def history(self, history: list[NeutralMessage]) -> list[NeutralMessage]:
        if not self._used:
            return history
        return [*history, neutral_user_message(_CONTINUATIONS[self._used - 1])]

    def finish(
        self, message: Any, done: StreamDone, text: str, has_calls: bool, model_id: str,
    ) -> tuple[list[NeutralMessage], str] | None:
        """Return a usable step, request continuation, or fail without committing it."""
        if message is None:
            raise SnowError(
                "model_stream_interrupted",
                f"The response stream of model {model_id!r} ended"
                " without a complete assistant message.",
                ("Retry the task; if it persists, switch models.",),
            )
        response = normalize_neutral_message(message)
        # Some endpoints supply text only in the final snapshot.
        if not text.strip() and not has_calls:
            text = response[-1].display_text()
        if has_calls or text.strip():
            self._used = 0
            return response, text
        if done.output_limited:
            if self._used < len(_CONTINUATIONS):
                self._used += 1
                return None
            raise SnowError(
                "model_response_truncated",
                "The model repeatedly reached its output limit without an answer or tool call.",
                ("Lower the reasoning effort, split the task, or use a model with a larger "
                 "output limit.",),
                details=done.diagnostics(),
            )
        raise SnowError(
            "model_empty_response",
            "The model returned no answer or tool call.",
            ("Check the stop reason and retry the task or switch models.",),
            details=done.diagnostics(),
        )
