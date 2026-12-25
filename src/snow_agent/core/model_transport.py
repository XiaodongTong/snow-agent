"""Shared SDK client construction, headers and provider error handling."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import re
import ssl
from collections.abc import Iterator, Mapping
from importlib import import_module
from typing import Any, Literal

from .agent_models import ModelEntry
from .errors import SnowError
from .logutil import log_event
from .model_limits import LimitSignal, classify_limit
from .tls_trust import trusted_context

#: Stall timeout (seconds) of the SDK transports: the official SDK default.
#: httpx applies it to every silent stretch of a request, so a response may
#: stream for any length of time and fails only when the provider sends
#: nothing this long (a reasoning model sends nothing while it reasons).
_STALL_TIMEOUT = 600.0

#: Connect timeout (seconds) for the model transports.
_HTTP_CONNECT_TIMEOUT = 30.0

_SDK_MODULES = {
    "anthropic": (
        "anthropic", "anthropic.lib.streaming._messages", "anthropic.types.parsed_message",
    ),
    "openai": ("openai",),
}
_ready_sdks: set[str] = set()


def _import_sdk(protocol: str) -> None:
    # Python's module locks also serialize a first request racing the warm-up.
    # Both callers must wait for those locks off the event loop.
    for module in _SDK_MODULES[protocol]:
        import_module(module)


async def prepare_model_sdk(protocol: str) -> None:
    """Load only local SDK modules. Clients and credentials stay request-scoped."""
    if protocol not in _SDK_MODULES or protocol in _ready_sdks:
        return
    await asyncio.to_thread(_import_sdk, protocol)
    _ready_sdks.add(protocol)


_WireAPI = Literal["chat_completions", "responses", "messages"]
_RequestPhase = Literal["create_stream", "read_stream"]
_ErrorCategory = Literal[
    "authentication",
    "budget",
    "rate",
    "http_status",
    "timeout",
    "remote_protocol",
    "read_error",
    "connection",
    "certificate",
    "incomplete_stream",
    "provider_error",
    "unexpected",
]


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


def _resolve_headers(
    entry: ModelEntry, api_key: str, session_id: str | None = None
) -> dict[str, str] | None:
    """Resolve per-entry HTTP header overrides, substituting ``{api_key}`` / ``$api_key``.

    OpenCode gateways (``opencode.ai/inference`` and ``opencode.ai/zen``)
    reject chat requests without a stable per-conversation ``x-opencode-session``
    header (HTTP 400 ``MissingSessionID``), so the loop session's stable id is
    injected automatically; an explicit ``x-opencode-session`` in the entry's
    ``headers`` wins.
    """
    headers = {
        key: value.replace("{api_key}", api_key).replace("$api_key", api_key)
        for key, value in (entry.headers or {}).items()
    }
    if session_id and "x-opencode-session" not in headers and _is_opencode_gateway(entry.base_url):
        headers["x-opencode-session"] = session_id
    return headers or None


def _is_opencode_gateway(base_url: str) -> bool:
    """Whether ``base_url`` points at the OpenCode Console inference gateway."""
    from urllib.parse import urlparse

    parsed = urlparse(base_url)
    return parsed.hostname == "opencode.ai" and parsed.path.startswith(("/inference", "/zen"))


def _openai_sdk_client(base_url: str, api_key: str) -> Any:
    """Build the ``openai`` SDK client for Chat Completions and Responses requests.

    Module-level seam so tests inject a client bound to a scripted
    transport. The SDK retries nothing (``max_retries=0``): a silent
    retry would break the agent loop's cancellation semantics. The HTTP
    client is the SDK's own, built here only to hand it the TLS trust of
    :func:`trusted_context`.
    """
    import httpx2
    from openai import AsyncOpenAI, DefaultAsyncHttpxClient

    timeout = httpx2.Timeout(_STALL_TIMEOUT, connect=_HTTP_CONNECT_TIMEOUT)
    return AsyncOpenAI(
        base_url=base_url,
        api_key=api_key,
        max_retries=0,
        timeout=timeout,
        http_client=DefaultAsyncHttpxClient(
            base_url=base_url, timeout=timeout, verify=trusted_context()
        ),
    )


def _anthropic_sdk_client(base_url: str, api_key: str) -> Any:
    """Build the ``anthropic`` SDK client for Messages requests.

    Module-level seam so tests inject a client bound to a scripted
    ``httpx2`` transport. Retries stay off (``max_retries=0``). The HTTP
    client is the SDK's own, built here only to hand it the TLS trust of
    :func:`trusted_context`.
    """
    import httpx2
    from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient

    base_url = _anthropic_base_url(base_url)
    timeout = httpx2.Timeout(_STALL_TIMEOUT, connect=_HTTP_CONNECT_TIMEOUT)
    return AsyncAnthropic(
        base_url=base_url,
        api_key=api_key,
        max_retries=0,
        timeout=timeout,
        http_client=DefaultAsyncHttpxClient(
            base_url=base_url, timeout=timeout, verify=trusted_context()
        ),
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
    if isinstance(status, int) and 100 <= status <= 599:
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


def _related(err: BaseException) -> Iterator[BaseException]:
    """``err`` and every exception it names, shallowest first.

    Besides the explicit ``__cause__`` chain this follows ``__context__``
    and the exceptions a wrapper carries as its arguments: httpcore2 wraps
    the handshake failure in a ``ConnectError`` and the connection pool then
    detaches it from ``__cause__``, so the rejected certificate survives only
    there.
    """
    queue = [err]
    seen: set[int] = set()
    while queue:
        item = queue.pop(0)
        if id(item) in seen:
            continue
        seen.add(id(item))
        yield item
        for linked in (item.__cause__, item.__context__, *item.args):
            if isinstance(linked, BaseException):
                queue.append(linked)


def _cause_name(err: BaseException) -> str | None:
    """Class name of the deepest exception behind ``err``; never its message."""
    name = type(err).__name__
    for cause in _related(err):
        name = type(cause).__name__
    return name


def _certificate_error(err: BaseException) -> ssl.SSLCertVerificationError | None:
    """The rejected certificate behind a transport failure, if that is what failed."""
    return next(
        (cause for cause in _related(err) if isinstance(cause, ssl.SSLCertVerificationError)),
        None,
    )


def _transport_category(err: BaseException) -> _ErrorCategory:
    """Classify transport types along the SDK's explicit cause chain.

    A rejected certificate ranks first wherever the failure names one:
    httpx2 folds it into ``ConnectError`` with the DNS and refusal errors.
    """
    import httpx2

    if _certificate_error(err) is not None:
        return "certificate"
    seen: set[int] = set()
    cause: BaseException | None = err
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, httpx2.RemoteProtocolError):
            return "remote_protocol"
        if isinstance(cause, httpx2.ReadError):
            return "read_error"
        if isinstance(cause, (httpx2.ConnectError, httpx2.ProxyError)):
            return "connection"
        cause = cause.__cause__
    return "unexpected"


def _trace_fingerprint(err: BaseException) -> str | None:
    """Correlate structured IDs without echoing untrusted response fields."""
    body = getattr(err, "body", None)
    for source in (body, _field(body, "error"), err):
        for name in ("trace_id", "request_id"):
            value = _field(source, name)
            if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value):
                return hashlib.sha256(value.encode("ascii")).hexdigest()[:16]
    return None


def _log_model_error(
    entry: ModelEntry,
    wire_api: _WireAPI,
    phase: _RequestPhase,
    category: _ErrorCategory,
    failure: SnowError,
    status: int | None,
    trace_fingerprint: str | None = None,
) -> SnowError:
    log_event(
        "agent_model_error",
        protocol=entry.protocol,
        provider=entry.provider,
        wire_api=wire_api,
        phase=phase,
        category=category,
        code=failure.code,
        status_code=status,
        trace_fingerprint=trace_fingerprint,
        cause=failure.details.get("cause"),
    )
    return failure


def _map_provider_error(
    entry: ModelEntry,
    err: BaseException,
    *,
    wire_api: _WireAPI,
    phase: _RequestPhase,
    stream: Any,
) -> SnowError:
    """Map SDK failures and log only controlled categories and metadata."""
    status = _status_code(err)
    failure, category = _provider_failure(entry, err, status, phase, wire_api)
    response_status = status or _status_code(_field(stream, "response"))
    return _log_model_error(
        entry, wire_api, phase, category, failure, response_status,
        _trace_fingerprint(err) if status == 529 else None,
    )


def context_overflow() -> SnowError:
    return SnowError(
        "model_context_overflow",
        "The model rejected the context length. User input and the latest tool batch"
        " must fit intact.",
        next_steps=("Choose a model with a larger context window or reduce the input.",),
    )


def _context_rejected(body: Any) -> bool:
    if isinstance(body, Mapping):
        error = body.get("error", body)
        if isinstance(error, Mapping):
            for name in ("code", "type"):
                if error.get(name) in (
                    "context_length_exceeded", "context_window_exceeded",
                    "prompt_too_long", "input_too_long",
                ):
                    return True
            error = error.get("message")
        body = error
    return isinstance(body, str) and bool(re.search(
        r"(?i)\b(?:(?:prompt|input) (?:is )?too long|context length exceeded|"
        r"maximum context length is [\d,]+ tokens.{0,100}(?:requested|messages resulted)|"
        r"(?:input|prompt).{0,60}exceeds? "
        r"(?:the )?(?:maximum |model.s )?context (?:length|window))\b", body
    ))


def _provider_failure(
    entry: ModelEntry,
    err: BaseException,
    status: int | None,
    phase: _RequestPhase,
    wire_api: _WireAPI,
) -> tuple[SnowError, _ErrorCategory]:
    provider = entry.provider
    error_type = _provider_error_type(err)
    body = getattr(err, "body", None)
    response = getattr(err, "response", None)
    limit = classify_limit(
        base_url=entry.base_url,
        status=status,
        body=body,
        headers=getattr(response, "headers", None) or {},
    )
    if status == 401 or error_type == "authentication_error" or (status == 403 and limit is None):
        label = f"HTTP {status}" if status in (401, 403) else f"error type {error_type}"
        return SnowError(
            "model_auth_failed",
            f"The {provider} endpoint rejected the credentials ({label}) for model {entry.id!r}.",
            next_steps=(_credential_step(entry),),
            details={"model_id": entry.id, "provider": provider, "status_code": status},
        ), "authentication"
    if limit is not None:
        return ModelLimitError(limit, entry, status), "budget" if limit.kind == "budget" else "rate"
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
            f"The model response of {entry.id!r} stalled: the {provider} endpoint {stalled}.",
            next_steps=(
                "Retry the task; repeated timeouts suggest the"
                " endpoint is unreachable or too slow.",
            ),
            details=_transport_details(entry, status, _cause_name(err)),
        ), "timeout"
    if status in (None, 400, 413, 422) and _context_rejected(body):
        return context_overflow(), "provider_error"
    # Only a failure without an HTTP status is explained by its exception.
    cause = None
    if status is not None:
        category = "http_status"
    elif body is not None:
        category = "provider_error"
    else:
        category = _transport_category(err)
        cause = _cause_name(err)
        if category == "certificate":
            return _certificate_failure(entry, err, cause), category

    message = f"The request to the {provider} endpoint for model {entry.id!r} failed"
    if wire_api != "messages":
        if phase == "read_stream" and category in ("remote_protocol", "read_error"):
            return _stream_interrupted(entry, read_disconnected=True), category
        if phase == "create_stream" and category in ("remote_protocol", "read_error", "connection"):
            message = (
                f"Could not establish a response from the {provider} endpoint"
                f" for model {entry.id!r}"
            )
    next_step = (
        ("Verify the model id and base_url of the model entry in the models.yaml file, then retry.")
        if status == 404 or error_type == "not_found_error"
        else (
            "Check network reachability of the configured base_url,"
            " then retry; switch models with the model menu if it persists."
        )
    )
    details = _transport_details(entry, status, cause)
    if status == 529:
        details["transient"] = True
        next_step = "Retry later or switch models if the endpoint keeps returning HTTP 529."
    elif category in ("remote_protocol", "read_error", "connection"):
        details["transient"] = True
    return SnowError(
        "model_request_failed",
        message + (f" (HTTP {status})." if status is not None else "."),
        next_steps=(next_step,),
        details=details,
    ), category


def _transport_details(
    entry: ModelEntry, status: int | None, cause: str | None
) -> dict[str, Any]:
    """Identify the model and the failure; ``cause`` names the exception class."""
    details: dict[str, Any] = {
        "model_id": entry.id, "provider": entry.provider, "status_code": status,
    }
    if cause is not None:
        details["cause"] = cause
    return details


def _certificate_failure(
    entry: ModelEntry, err: BaseException, cause: str | None
) -> SnowError:
    """A certificate this machine could not verify; retrying cannot change it.

    The verify code is reported, not interpreted: OpenSSL and the macOS trust
    evaluation number their results each in its own way, and a root this
    machine does not trust is by far the most common one. The steps lead
    with it.
    """
    code = getattr(_certificate_error(err), "verify_code", None)
    details: dict[str, Any] = {
        "model_id": entry.id, "provider": entry.provider, "status_code": None,
        "verify_code": code,
    }
    if cause is not None:
        details["cause"] = cause
    outcome = f" (verify code {code})" if code is not None else ""
    return SnowError(
        "model_certificate_verification_failed",
        f"The {entry.provider} endpoint for model {entry.id!r} presented a TLS certificate"
        f" that could not be verified{outcome}.",
        next_steps=(
            "Trust the root that signed the endpoint's certificate, then retry: install the"
            " system CA bundle (ca-certificates) in a container, or point SSL_CERT_FILE at a"
            " bundle that includes the root, such as a private root or the root of a"
            " TLS-inspecting proxy. For other verify codes, check that base_url matches the"
            " certificate's hostname and that this machine's clock is right.",
        ),
        details=details,
    )


def _stream_ended(
    entry: ModelEntry, wire_api: _WireAPI, stream: Any, *, failed: bool = False, body: Any = None
) -> SnowError:
    """Report an SDK stream that ended without a successful completion signal."""
    status = _status_code(_field(stream, "response"))
    if failed:
        signal = classify_limit(base_url=entry.base_url, status=None, body=body, headers={})
        if signal is not None:
            category = "budget" if signal.kind == "budget" else "rate"
            return _log_model_error(
                entry,
                wire_api,
                "read_stream",
                category,
                ModelLimitError(signal, entry, None),
                status,
            )
        if _context_rejected(body):
            return _log_model_error(
                entry, wire_api, "read_stream", "provider_error", context_overflow(), status
            )
    category = "provider_error" if failed else "incomplete_stream"
    return _log_model_error(
        entry, wire_api, "read_stream", category, _stream_interrupted(entry), status
    )


def _stream_interrupted(entry: ModelEntry, *, read_disconnected: bool = False) -> SnowError:
    detail = (
        "The connection was interrupted while reading the response stream"
        if read_disconnected
        else "The provider did not report completion of the response stream"
    )
    return SnowError(
        "model_stream_interrupted",
        f"{detail} for model {entry.id!r}.",
        next_steps=(
            "Retry the task. If interruptions persist, check the model endpoint and any proxy.",
        ),
        details={"model_id": entry.id, "provider": entry.provider, "transient": True},
    )
