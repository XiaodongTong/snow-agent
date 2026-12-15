"""Local diagnostics for a single completed assistant step."""

from __future__ import annotations

from time import monotonic_ns

from .agent_context import RequestBudget
from .model_messages import (
    RequestMetrics,
    StreamDone,
    TextDelta,
    ThinkingDelta,
    TokenUsage,
    ToolCall,
    ToolCallInvalid,
)

_NS_PER_MS = 1_000_000


class RequestTimer:
    """One fresh timer per stream attempt. Only paired steps join history."""

    def __init__(self) -> None:
        self._first_ms: int | None = None
        self._usage: TokenUsage | None = None
        self._tool_ns = 0
        self._start = monotonic_ns()

    def observe(self, event: object) -> None:
        if isinstance(event, StreamDone):
            self._usage = event.usage
        if self._first_ms is None and (
            isinstance(event, (ToolCall, ToolCallInvalid))
            or (isinstance(event, (TextDelta, ThinkingDelta)) and event.text)
        ):
            self._first_ms = (monotonic_ns() - self._start) // _NS_PER_MS

    def end_model(self) -> None:
        self._model_ms = (monotonic_ns() - self._start) // _NS_PER_MS

    def start_tool(self) -> None:
        self._tool_start = monotonic_ns()

    def end_tool(self) -> int:
        elapsed = monotonic_ns() - self._tool_start
        self._tool_ns += elapsed
        return elapsed // _NS_PER_MS

    def metrics(
        self, request_no: int, budget: RequestBudget,
        *, calls: int = 0, errors: int = 0,
    ) -> RequestMetrics:
        usage = self._usage
        return RequestMetrics(
            request_no=request_no,
            first_event_ms=self._first_ms,
            model_ms=self._model_ms,
            tool_batch_ms=self._tool_ns // _NS_PER_MS,
            tool_call_count=calls,
            tool_error_count=errors,
            estimated_input_tokens=budget.input_tokens,
            context_window=budget.context_window,
            input_tokens=usage.input_tokens if usage else None,
            output_tokens=usage.output_tokens if usage else None,
            reasoning_tokens=usage.reasoning_tokens if usage else None,
            cached_input_tokens=usage.cached_input_tokens if usage else None,
            cache_creation_input_tokens=usage.cache_creation_input_tokens if usage else None,
        )
