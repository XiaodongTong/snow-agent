"""Shared SDK client construction, headers and provider error handling."""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from typing import Any

from .agent_models import ModelEntry
from .errors import SnowError
from .logutil import log_event
from .model_limits import LimitSignal, classify_limit

#: Stall timeout (seconds) of the SDK transports: the official SDK default.
#: httpx applies it to every silent stretch of a request, so a response may
#: stream for any length of time and fails only when the provider sends
#: nothing this long (a reasoning model sends nothing while it reasons).
_STALL_TIMEOUT = 600.0

#: Connect timeout (seconds) for the model transports.
_HTTP_CONNECT_TIMEOUT = 30.0


def _anthropic_base_url(base_url: str) -> str:
    """Normalize an Anthropic base URL for the official ``anthropic`` SDK.

    The SDK appends ``/v1/messages`` and ``/v1/models`` itself, so a trailing
    ``/v1`` (as listed by models.dev for some Anthropic-compatible endpoints)
    is stripped to avoid ``/v1/v1/...``.
    """
    cleaned = base_url.rstrip("/")
    if cleaned.endswith("/v1"):
        cleaned = cleaned[: -len("/v1")]
    return cleaned


def _resolve_headers(entry: ModelEntry, api_key: str) -> dict[str, str] | None:
    """Resolve per-entry HTTP header overrides, substituting ``{api_key}`` / ``$api_key``."""
    if not entry.headers:
        return None
    return {
        key: value.replace("{api_key}", api_key).replace("$api_key", api_key)
        for key, value in entry.headers.items()
    }


def _openai_sdk_client(base_url: str, api_key: str) -> Any:
    """Build the ``openai`` SDK client for Chat Completions and Responses requests.

    Module-level seam so tests inject a client bound to a scripted
    transport. The SDK retries nothing (``max_retries=0``): a silent
    retry would break the agent loop's cancellation semantics.
    """
    import httpx2
    from openai import AsyncOpenAI

    return AsyncOpenAI(
        base_url=base_url,
        api_key=api_key,
        max_retries=0,
        timeout=httpx2.Timeout(_STALL_TIMEOUT, connect=_HTTP_CONNECT_TIMEOUT),
    )


def _anthropic_sdk_client(base_url: str, api_key: str) -> Any:
    """Build the ``anthropic`` SDK client for Messages requests.

    Module-level seam so tests inject a client bound to a scripted
    ``httpx2`` transport. Retries stay off (``max_retries=0``).
    """
    import httpx2
    from anthropic import AsyncAnthropic

    return AsyncAnthropic(
        base_url=_anthropic_base_url(base_url),
        api_key=api_key,
        max_retries=0,
        timeout=httpx2.Timeout(_STALL_TIMEOUT, connect=_HTTP_CONNECT_TIMEOUT),
    )


def _field(obj: Any, name: str) -> Any:
    """Read ``name`` from a dict or an attribute object; ``None`` if absent."""
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


async def _aclose_quietly(resource: Any) -> None:
    """Close a stream or SDK client without raising."""
    close = getattr(resource, "aclose", None)
    if close is None:
        close = getattr(resource, "close", None)
    if close is None:
        return
    try:
        result = close()
        if inspect.isawaitable(result):
            await result
    except Exception:  # noqa: BLE001 - teardown must not mask the real outcome
        pass


def _status_code(err: BaseException) -> int | None:
    """The provider HTTP status carried by an exception, if any."""
    status = getattr(err, "status_code", None)
    if isinstance(status, int):
        return status
    return None


def _provider_error_type(err: BaseException) -> str | None:
    """Extract the structured error ``type`` from an SDK exception body, if any."""
    body = getattr(err, "body", None)
    if isinstance(body, Mapping):
        error = body.get("error")
        if isinstance(error, Mapping) and isinstance(error.get("type"), str):
            return error["type"]
        if isinstance(body.get("type"), str) and body.get("type") != "error":
            return body["type"]
    return None


def _is_timeout(err: BaseException) -> bool:
    """Whether ``err`` is the official SDKs' ``APITimeoutError`` (a stalled transport).

    The SDKs raise it from ``httpx2`` timeout exceptions both when a request
    cannot connect and when a stream stops delivering data. It is recognised
    by name so this module keeps loading without the SDKs.
    """
    cls = type(err)
    return cls.__name__ == "APITimeoutError" and cls.__module__.split(".", 1)[0] in {
        "openai",
        "anthropic",
    }


def _credential_step(entry: ModelEntry) -> str:
    """The recovery step naming where this entry's key lives."""
    if entry.api_key is not None:
        return f"Check the inline 'api_key' of model entry {entry.id!r} in the models.yaml file."
    return (
        f"Check the key file {entry.api_key_path} named by"
        f" model entry {entry.id!r} in the models.yaml file."
    )


class ModelLimitError(SnowError):
    """A mapped model request error with safe, typed recovery information."""

    def __init__(self, signal: LimitSignal, entry: ModelEntry, status: int | None) -> None:
        self.signal = signal
        super().__init__(
            "model_quota_exhausted" if signal.kind == "budget" else "model_rate_limited",
            f"The {entry.provider} endpoint limited requests for model {entry.id!r}.",
            details={"model_id": entry.id, "provider": entry.provider, "status_code": status},
        )


def _stream_limit(entry: ModelEntry, body: Any) -> ModelLimitError | None:
    signal = classify_limit(base_url=entry.base_url, status=None, body=body, headers={})
    return ModelLimitError(signal, entry, None) if signal is not None else None


def _map_provider_error(entry: ModelEntry, err: BaseException) -> SnowError:
    """Map a provider/stream exception to a SnowError with a safe message.

    The message carries the failure category and provider status code only;
    API key material, auth headers and provider error bodies never enter it.
    """
    protocol = entry.protocol
    provider = entry.provider
    status = _status_code(err)
    error_type = _provider_error_type(err)
    response = getattr(err, "response", None)
    limit = classify_limit(
        base_url=entry.base_url,
        status=status,
        body=getattr(err, "body", None),
        headers=getattr(response, "headers", None) or {},
    )
    log_event(
        "agent_model_error",
        protocol=protocol,
        provider=provider,
        status_code=status,
        category=limit.kind if limit is not None else type(err).__name__,
    )
    if status == 401 or error_type == "authentication_error" or (status == 403 and limit is None):
        label = f"HTTP {status}" if status in (401, 403) else f"error type {error_type}"
        return SnowError(
            "model_auth_failed",
            f"The {provider} endpoint rejected the credentials ({label}) for model {entry.id!r}.",
            next_steps=(_credential_step(entry),),
            details={"model_id": entry.id, "provider": provider, "status_code": status},
        )
    if limit is not None:
        return ModelLimitError(limit, entry, status)
    if _is_timeout(err):
        # The SDK chains the httpx2 exception it wrapped, which tells a
        # failed connection from a stream that stopped delivering data.
        stalled = (
            f"did not connect within {_HTTP_CONNECT_TIMEOUT:g}s"
            if type(err.__cause__).__name__ == "ConnectTimeout"
            else f"sent no data for {_STALL_TIMEOUT:g}s"
        )
        return SnowError(
            "model_request_timeout",
            f"The model response of {entry.id!r} stalled:"
            f" the {provider} endpoint {stalled}.",
            next_steps=(
                "Retry the task; repeated timeouts suggest the"
                " endpoint is unreachable or too slow.",
            ),
            details={"model_id": entry.id, "provider": provider, "status_code": status},
        )
    next_step = (
        ("Verify the model id and base_url of the model entry in the models.yaml file, then retry.")
        if status == 404 or error_type == "not_found_error"
        else (
            "Check network reachability of the configured base_url,"
            " then retry; switch models with the model menu if it persists."
        )
    )
    return SnowError(
        "model_request_failed",
        f"The request to the {provider} endpoint for model {entry.id!r} failed"
        + (f" (HTTP {status})." if status is not None else "."),
        next_steps=(next_step,),
        details={"model_id": entry.id, "provider": provider, "status_code": status},
    )


def _stream_interrupted(entry: ModelEntry) -> SnowError:
    return SnowError(
        "model_stream_interrupted",
        f"The response stream of model {entry.id!r} ended before the provider reported completion.",
        next_steps=(
            "Retry the task; repeated interruptions suggest a connectivity or endpoint problem.",
        ),
        details={"model_id": entry.id, "provider": entry.provider},
    )
