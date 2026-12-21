"""Decision model directory fetched from models.dev.

Decision models answer typed yes/no, choice and score questions with
probabilities instead of generating text; Snow asks them one yes/no
question per automatic Buddy follow-up (:mod:`snow_agent.core.agent_decisions`).
This directory says which providers serve such models and where to call
them: it is the models.dev v2 document filtered to ``type=decision``
(``https://models.dev/experimental/v2.0/api.json?type=decision``). The v1
document of the chat catalog omits decision models by default and, even
with ``?type=decision``, leaves out every ``v2_only`` record (TypeSafe,
Google, OpenCode Go, ...), so it cannot answer this question.

Each provider record carries its models with the endpoint and wire protocol
to call. Only protocols Snow speaks are kept (:data:`PROTOCOLS`); a model on
another protocol, a deprecated model or one without a usable ``base_url``
is skipped with a diagnostic, and a provider left without models is not
listed. Models are ordered newest release first.

Caching follows the chat catalog (:mod:`snow_agent.core.provider_catalog`):
the document is cached under the configuration directory and served offline
for :data:`CATALOG_TTL_SECONDS`; an older cache is refreshed once by a
conditional request on the stored ``etag`` (``200`` replaces the document,
``304`` only renews its age), a failed refresh serves the stale cache and is
not retried for :data:`CATALOG_RETRY_SECONDS`, and only a failure without
any cache raises ``decision_catalog_unavailable``.
:func:`read_cached_decision_catalog` reads the cache purely offline.
``SNOW_AGENT_DECISION_CATALOG_URL`` overrides the endpoint.

Fault tolerance: models.dev is a community directory without field-level
schema guarantees. A record that is not a mapping, a malformed provider id,
an unusable model record or a damaged cache file never crashes the process:
the record is skipped and logged, the remaining providers are served, and a
downloaded document that lists no usable provider never replaces a cache.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from .agent_models import _CONTROL_RE, _PROVIDER_ID_RE, _base_url_problem
from .config import ConfigStore
from .errors import SnowError
from .logutil import log_event
from .provider_catalog import CATALOG_RETRY_SECONDS, CATALOG_TTL_SECONDS, CatalogDownload

DECISION_CATALOG_URL_ENV = "SNOW_AGENT_DECISION_CATALOG_URL"
DEFAULT_DECISION_CATALOG_URL = "https://models.dev/experimental/v2.0/api.json?type=decision"
DECISION_CATALOG_FILENAME = "decision-catalog.json"

#: Wire protocols Snow can call, and the path each one posts to unless the
#: directory states a ``path`` of its own.
PROTOCOLS = ("systemone", "decisions")
DEFAULT_PATHS = {"systemone": "/systemone", "decisions": "/decisions"}

_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_WHITESPACE_RE = re.compile(r"\s")
_RELEASE_RE = re.compile(r"\d{4}-\d{2}(?:-\d{2})?")


@dataclass(frozen=True)
class DecisionEndpoint:
    """Where one decision model is called, and in which wire protocol."""

    protocol: str
    base_url: str
    #: The request path when the host departs from the protocol's usual one.
    path: str | None = None

    @property
    def url(self) -> str:
        """The URL a decision request is posted to."""
        default = DEFAULT_PATHS[self.protocol]
        return self.base_url.rstrip("/") + (self.path if self.path is not None else default)


@dataclass(frozen=True)
class CatalogDecisionModel:
    """One decision model the directory lists for a provider."""

    id: str
    provider: str
    endpoint: DecisionEndpoint
    #: ISO release date, ``None`` when the directory states none.
    release_date: str | None = None


@dataclass(frozen=True)
class CatalogDecisionProvider:
    """One directory provider with its usable decision models."""

    id: str
    name: str
    doc: str | None
    env: tuple[str, ...]
    models: tuple[CatalogDecisionModel, ...]


class DecisionCatalog:
    """Read-access view over one decision directory document."""

    def __init__(self, raw: Any) -> None:
        self._providers = _parse_document(raw)

    def providers(self) -> list[CatalogDecisionProvider]:
        """The providers with at least one usable model, by display name."""
        return sorted(self._providers.values(), key=lambda item: (item.name.lower(), item.id))

    def provider(self, provider_id: str) -> CatalogDecisionProvider | None:
        """The directory provider ``provider_id``, when it has usable models."""
        return self._providers.get(provider_id) if isinstance(provider_id, str) else None

    def models_for(self, provider_id: str) -> tuple[CatalogDecisionModel, ...]:
        """``provider_id``'s models, newest release first; empty when unknown."""
        record = self.provider(provider_id)
        return record.models if record is not None else ()


# ---- parsing ----------------------------------------------------------------


def _text(value: Any) -> str | None:
    """A printable, trimmed string without control characters, else ``None``."""
    if not isinstance(value, str) or not value or not value.isprintable() or value != value.strip():
        return None
    return None if _CONTROL_RE.search(value) else value


def _http_url(value: Any) -> str | None:
    """An absolute http(s) URL without a control character, else ``None``."""
    if not isinstance(value, str) or not value or _CONTROL_RE.search(value):
        return None
    parts = urlsplit(value)
    return value if parts.scheme in ("http", "https") and parts.hostname else None


def _model_skipped(provider_id: str, model_id: object, reason: str) -> None:
    log_event(
        "decision_catalog_model_skipped", provider=provider_id, model=str(model_id), reason=reason
    )


def _provider_skipped(provider_id: object, reason: str) -> None:
    log_event(
        "decision_catalog_provider_skipped", provider=str(provider_id), reason=reason
    )


def base_url_problem(value: Any) -> str | None:
    """Why ``value`` cannot serve as an endpoint base URL; ``None`` when it can.

    Besides what the models.yaml parser rejects, an environment template
    (``${ACCOUNT_ID}``) is refused: Snow resolves no account variables.
    """
    if not isinstance(value, str):
        return "is not a string"
    return "holds an environment variable template" if "${" in value else _base_url_problem(value)


def valid_request_path(path: Any) -> bool:
    """Whether ``path`` is absent or an absolute path without control characters."""
    if path is None:
        return True
    return (
        isinstance(path, str) and path.startswith("/") and _CONTROL_RE.search(path) is None
    )


def _endpoint(
    provider_id: str, model_id: str, raw_api: Mapping[str, Any], recommended: Any
) -> DecisionEndpoint | None:
    """The endpoint of one model: its recommended supported protocol first.

    ``None`` (with a diagnostic) when no entry speaks a supported protocol,
    or the chosen entry's ``base_url`` or ``path`` is unusable. A
    ``base_url`` holding an environment template (``${ACCOUNT_ID}``) is
    unusable: Snow resolves no account variables.
    """
    names = [recommended] if isinstance(recommended, str) else []
    for name in dict.fromkeys([*names, *raw_api]):
        if name not in PROTOCOLS or name not in raw_api:
            continue
        entry = raw_api[name]
        base_url = entry.get("base_url") if isinstance(entry, Mapping) else None
        if base_url_problem(base_url) is not None:
            _model_skipped(provider_id, model_id, "invalid_base_url")
            return None
        path = entry.get("path") if isinstance(entry, Mapping) else None
        if not valid_request_path(path):
            _model_skipped(provider_id, model_id, "invalid_path")
            return None
        return DecisionEndpoint(name, base_url.rstrip("/"), path)
    _model_skipped(provider_id, model_id, "unsupported_protocol")
    return None


def _model(provider_id: str, model_id: Any, raw: Any) -> CatalogDecisionModel | None:
    """One usable decision model, ``None`` for anything else."""
    if not isinstance(raw, Mapping) or raw.get("type") != "decision":
        return None
    if _text(model_id) is None or _WHITESPACE_RE.search(model_id) or len(model_id) > 200:
        _model_skipped(provider_id, model_id, "invalid_model_id")
        return None
    if raw.get("status") == "deprecated":
        _model_skipped(provider_id, model_id, "deprecated")
        return None
    raw_api = raw.get("api")
    if not isinstance(raw_api, Mapping) or not raw_api:
        _model_skipped(provider_id, model_id, "missing_api")
        return None
    endpoint = _endpoint(provider_id, model_id, raw_api, raw.get("recommended_api"))
    if endpoint is None:
        return None
    release = raw.get("release_date")
    dated = release if isinstance(release, str) and _RELEASE_RE.fullmatch(release) else None
    return CatalogDecisionModel(
        id=model_id, provider=provider_id, endpoint=endpoint, release_date=dated
    )


def _env_names(raw_env: Any) -> tuple[str, ...]:
    """The provider's well-formed environment variable names, in order."""
    names = raw_env if isinstance(raw_env, list) else []
    return tuple(dict.fromkeys(
        name for name in names if isinstance(name, str) and _ENV_NAME_RE.match(name)
    ))


def _provider(provider_id: Any, info: Any) -> CatalogDecisionProvider | None:
    """One provider with its usable models; ``None`` when it has none."""
    if not isinstance(provider_id, str) or _PROVIDER_ID_RE.match(provider_id) is None:
        _provider_skipped(provider_id, "invalid_provider_id")
        return None
    if not isinstance(info, Mapping):
        _provider_skipped(provider_id, "invalid_record_type")
        return None
    raw_models = info.get("models")
    if not isinstance(raw_models, Mapping):
        _provider_skipped(provider_id, "invalid_models")
        return None
    models = [
        model for model_id, raw in raw_models.items()
        if (model := _model(provider_id, model_id, raw)) is not None
    ]
    if not models:
        _provider_skipped(provider_id, "no_usable_models")
        return None
    models.sort(key=lambda item: item.id)
    models.sort(key=lambda item: item.release_date or "", reverse=True)
    return CatalogDecisionProvider(
        id=provider_id,
        name=_text(info.get("name")) or provider_id,
        doc=_http_url(info.get("doc")),
        env=_env_names(info.get("env")),
        models=tuple(models),
    )


def _parse_document(raw: Any) -> dict[str, CatalogDecisionProvider]:
    """The usable providers of one directory document, keyed by id."""
    if not isinstance(raw, Mapping):
        log_event("decision_catalog_invalid", reason=type(raw).__name__)
        return {}
    return {
        provider.id: provider
        for provider_id, info in raw.items()
        if (provider := _provider(provider_id, info)) is not None
    }


# ---- loading and caching ----------------------------------------------------


class _CacheEntry(NamedTuple):
    fetched_at: float
    document: Mapping[str, Any]
    etag: str | None
    refresh_failed_at: float | None


def decision_catalog_cache_path() -> Path:
    """The cache file location inside the user configuration directory."""
    return ConfigStore().base_dir / DECISION_CATALOG_FILENAME


def load_decision_catalog(
    *, fetch: Callable[[str, str | None], CatalogDownload] | None = None
) -> DecisionCatalog:
    """Load the decision directory, refreshing the cache only when it can help.

    Same policy as :func:`snow_agent.core.provider_catalog.load_catalog`: a
    cache younger than :data:`CATALOG_TTL_SECONDS` is served as-is; a cache
    whose last refresh failed less than :data:`CATALOG_RETRY_SECONDS` ago is
    served stale without touching the network. Otherwise one conditional
    download runs through ``fetch`` (the HTTP transport; tests inject fakes)
    with the stored ``etag`` as ``If-None-Match``. ``200`` rewrites the cache
    with the new document and etag; ``304 Not Modified`` keeps the cached
    document and only renews the cache age. On failure the stale cache is
    served and the failure recorded; with no cache at all the failure
    surfaces as ``decision_catalog_unavailable``.
    """
    cache_path = decision_catalog_cache_path()
    cached = _read_cache(cache_path)
    now = time.time()
    if cached is not None:
        if now - cached.fetched_at < CATALOG_TTL_SECONDS:
            return DecisionCatalog(cached.document)
        failed = cached.refresh_failed_at
        if failed is not None and now - failed < CATALOG_RETRY_SECONDS:
            return DecisionCatalog(cached.document)
    url = os.environ.get(DECISION_CATALOG_URL_ENV) or DEFAULT_DECISION_CATALOG_URL
    try:
        download = (fetch or _http_fetch)(url, cached.etag if cached is not None else None)
        document = download.document
        if document is None and cached is None:
            raise ValueError("304 Not Modified without a cached document")
        if document is not None and not _parse_document(document):
            raise ValueError("directory document lists no usable decision provider")
    except Exception as err:  # noqa: BLE001 - any transport failure falls back
        if cached is not None:
            _mark_refresh_failed(cache_path, cached)
            log_event("decision_catalog_stale_served", reason=type(err).__name__)
            return DecisionCatalog(cached.document)
        raise _unavailable(url, err) from err
    if document is None:
        document, etag = cached.document, download.etag or cached.etag
    else:
        etag = download.etag
    _write_cache(
        cache_path, document=document, fetched_at=time.time(), etag=etag, refresh_failed_at=None
    )
    catalog = DecisionCatalog(document)
    log_event("decision_catalog_refreshed", providers=len(catalog.providers()))
    return catalog


def read_cached_decision_catalog() -> DecisionCatalog | None:
    """The valid cached directory, read purely offline; ``None`` without one.

    Never touches the network and never writes.
    """
    cached = _read_cache(decision_catalog_cache_path())
    return DecisionCatalog(cached.document) if cached is not None else None


def _http_fetch(url: str, etag: str | None = None) -> CatalogDownload:
    """Download the directory document, conditionally when ``etag`` is known.

    A ``304 Not Modified`` answer yields ``CatalogDownload(None, etag)``;
    otherwise the response body is parsed and returned with its ``etag``.
    httpx2 loads lazily.
    """
    import httpx2

    headers = {"If-None-Match": etag} if etag else None
    with httpx2.Client(timeout=httpx2.Timeout(30.0, connect=10.0), follow_redirects=True) as client:
        response = client.get(url, headers=headers)
        if response.status_code == 304:
            return CatalogDownload(None, etag)
        response.raise_for_status()
        payload = response.json()
    if not _parse_document(payload):
        raise ValueError("directory document lists no usable decision provider")
    return CatalogDownload(payload, response.headers.get("etag") or None)


def _read_cache(cache_path: Path) -> _CacheEntry | None:
    """The cached record; ``None`` when absent, damaged or listing no provider."""
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    fetched_at, document = payload.get("fetched_at"), payload.get("catalog")
    if (
        not isinstance(fetched_at, (int, float)) or not isinstance(document, dict)
        or not _parse_document(document)
    ):
        return None
    raw_etag, raw_failed = payload.get("etag"), payload.get("refresh_failed_at")
    return _CacheEntry(
        fetched_at=float(fetched_at),
        document=document,
        etag=raw_etag if isinstance(raw_etag, str) and raw_etag else None,
        refresh_failed_at=float(raw_failed) if isinstance(raw_failed, (int, float)) else None,
    )


def _write_cache(
    cache_path: Path,
    *,
    document: Mapping[str, Any],
    fetched_at: float,
    etag: str | None,
    refresh_failed_at: float | None,
) -> None:
    """Atomically (re)write the cache file with owner-only permissions."""
    ConfigStore(base_dir=cache_path.parent).ensure_layout()
    payload = json.dumps(
        {
            "fetched_at": fetched_at, "catalog": document,
            "etag": etag, "refresh_failed_at": refresh_failed_at,
        }
    ) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=DECISION_CATALOG_FILENAME + ".", suffix=".tmp", dir=cache_path.parent
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, cache_path)
        dir_fd = os.open(cache_path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _mark_refresh_failed(cache_path: Path, cached: _CacheEntry) -> None:
    """Best-effort: record the failed refresh, keeping document, age and etag.

    Write errors are ignored: serving the stale cache must never turn a
    failed refresh into a crash.
    """
    try:
        _write_cache(
            cache_path,
            document=cached.document,
            fetched_at=cached.fetched_at,
            etag=cached.etag,
            refresh_failed_at=time.time(),
        )
    except Exception:  # noqa: BLE001 - runs inside load_decision_catalog's fallback
        pass


def _unavailable(url: str, err: BaseException) -> SnowError:
    return SnowError(
        "decision_catalog_unavailable",
        "The decision model directory could not be downloaded and no cached copy exists.",
        next_steps=(
            "Check network reachability of the directory endpoint and retry;"
            " the directory is fetched once and then cached for offline use.",
            f"Point {DECISION_CATALOG_URL_ENV} at a reachable mirror of the directory"
            " when the default endpoint is not reachable.",
        ),
        details={"url": url, "reason": type(err).__name__, "detail": str(err) or None},
    )
