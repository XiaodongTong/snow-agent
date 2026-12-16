"""Curated mainstream provider directory bundled with the package.

models.dev lists hundreds of providers, most of them unknown to the people
the guided setup addresses. The wizard therefore opens on the mainstream
rows defined in ``provider_directory.yaml`` - model companies in China and
abroad, plus the aggregator platforms - and finds the rest through its
filter box (:func:`extended_providers`). The directory is a bundled offline
resource, so the provider page never waits for models.dev; the fetched
catalog only refines it.

Resolution order for one curated row's endpoint facts: a valid catalog
record for the same id always wins, then the row's own ``base_url`` /
``protocol``, then the bundled ``provider_endpoints.yaml`` table. The
display name and the filter keywords always come from the row: catalog
names are not curated (``xai`` is listed there as ``SpaceXSI``).

Fault tolerance mirrors the catalog: a directory file that is unreadable or
not valid YAML is discarded and logged as ``provider_directory_invalid``;
a row with an invalid id, group, name or endpoint is skipped and
logged as ``provider_directory_entry_skipped``, while unusable keywords
or a malformed ``env`` degrade to empty/``None``. The wizard then lists the
remaining rows. The default file is cached for the process; ``path``
bypasses that cache so tests can inject a damaged file.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .agent_models import _CONTROL_RE, _PROVIDER_ID_RE, _base_url_problem
from .logutil import log_event
from .provider_catalog import CatalogProvider, ProviderCatalog, load_provider_endpoints

DIRECTORY_FILENAME = "provider_directory.yaml"

#: Display order of the curated groups.
DIRECTORY_GROUPS = ("china", "global", "platform")

#: English heading of each group on the provider page.
GROUP_LABELS = {
    "china": "Model companies · China",
    "global": "Model companies · International",
    "platform": "Aggregator platforms",
}

_DIRECTORY_PATH = Path(__file__).with_name(DIRECTORY_FILENAME)
_PROTOCOLS = frozenset({"openai", "anthropic"})
_CACHED_ENTRIES: tuple[DirectoryEntry, ...] | None = None


@dataclass(frozen=True)
class DirectoryEntry:
    """One bundled directory row, validated."""

    id: str
    group: str
    name: str
    keywords: tuple[str, ...]
    base_url: str | None
    protocol: str | None
    env_var: str | None


@dataclass(frozen=True)
class DirectoryProvider:
    """One curated provider resolved for the wizard, plus how the page groups it."""

    provider: CatalogProvider
    group: str
    keywords: tuple[str, ...]

    def matches(self, needle: str) -> bool:
        """Whether the lower-cased ``needle`` hits the name, the id or a keyword."""
        hay = f"{self.provider.name} ({self.provider.id}) {' '.join(self.keywords)}"
        return not needle or needle in hay.casefold()


def load_directory(path: Path | None = None) -> tuple[DirectoryEntry, ...]:
    """The bundled rows in display order (group order, then file order)."""
    global _CACHED_ENTRIES
    if path is None and _CACHED_ENTRIES is not None:
        return _CACHED_ENTRIES
    entries = _read_directory(path if path is not None else _DIRECTORY_PATH)
    if path is None:
        _CACHED_ENTRIES = entries
    return entries


def curated_providers(catalog: ProviderCatalog | None = None) -> list[DirectoryProvider]:
    """The curated providers resolved for the wizard, in display order.

    ``catalog`` supplies the endpoint facts of the rows it knows (see the
    module docstring); ``None`` resolves every row offline.
    """
    out: list[DirectoryProvider] = []
    for entry in load_directory():
        record = catalog.provider(entry.id) if catalog is not None else None
        resolved = _resolve_entry(entry, record)
        if resolved is not None:
            out.append(resolved)
    return out


def resolve_directory_provider(
    provider_id: str, catalog: ProviderCatalog | None = None
) -> DirectoryProvider | None:
    """The curated provider ``provider_id``, or ``None`` when not curated or unusable."""
    entry = next((item for item in load_directory() if item.id == provider_id), None)
    if entry is None:
        return None
    record = catalog.provider(entry.id) if catalog is not None else None
    return _resolve_entry(entry, record)


def extended_providers(
    catalog: ProviderCatalog | None,
    needle: str,
    *,
    exclude: Collection[str],
) -> list[CatalogProvider]:
    """Catalog providers the filter text ``needle`` hits outside ``exclude``.

    An empty needle lists nothing: the unfiltered page shows the curated
    rows only. Matching compares the lower-cased needle with each
    provider's display name and id.
    """
    folded = needle.strip().casefold()
    if not folded or catalog is None:
        return []
    return [
        provider
        for provider in catalog.providers()
        if provider.id not in exclude
        and folded in f"{provider.name} ({provider.id})".casefold()
    ]


# ---- parsing ---------------------------------------------------------------


def _read_directory(path: Path) -> tuple[DirectoryEntry, ...]:
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError:
        log_event("provider_directory_invalid", reason="unreadable")
        return ()
    except yaml.YAMLError:
        log_event("provider_directory_invalid", reason="yaml_error")
        return ()
    if not isinstance(loaded, Mapping):
        log_event("provider_directory_invalid", reason=type(loaded).__name__)
        return ()
    rows = loaded.get("providers")
    if not isinstance(rows, list):
        log_event("provider_directory_invalid", reason=type(rows).__name__)
        return ()
    out: list[DirectoryEntry] = []
    for row in rows:
        entry = _parse_entry(row)
        if entry is not None and all(item.id != entry.id for item in out):
            out.append(entry)
    out.sort(key=lambda item: DIRECTORY_GROUPS.index(item.group))  # stable within a group
    return tuple(out)


def _parse_entry(row: Any) -> DirectoryEntry | None:
    if not isinstance(row, Mapping):
        log_event("provider_directory_entry_skipped", reason="invalid_record_type")
        return None
    provider_id = row.get("id")
    if not isinstance(provider_id, str) or _PROVIDER_ID_RE.match(provider_id) is None:
        log_event(
            "provider_directory_entry_skipped",
            provider=str(provider_id),
            reason="invalid_provider_id",
        )
        return None
    group = row.get("group")
    if group not in DIRECTORY_GROUPS:
        log_event(
            "provider_directory_entry_skipped", provider=provider_id, reason="invalid_group"
        )
        return None
    name = row.get("name")
    if not isinstance(name, str) or not name.strip() or _CONTROL_RE.search(name):
        log_event(
            "provider_directory_entry_skipped", provider=provider_id, reason="invalid_name"
        )
        return None
    keywords: list[str] = []
    raw_keywords = row.get("keywords")
    if raw_keywords is not None and not isinstance(raw_keywords, list):
        raw_keywords = []
    for keyword in raw_keywords or ():
        if isinstance(keyword, str) and keyword.strip() and not _CONTROL_RE.search(keyword):
            keywords.append(keyword.strip().casefold())

    base_url = row.get("base_url")
    protocol = row.get("protocol")
    if (base_url is None) != (protocol is None):
        log_event(
            "provider_directory_entry_skipped",
            provider=provider_id,
            reason="incomplete_endpoint",
        )
        return None
    if base_url is not None and (
        not isinstance(base_url, str)
        or not base_url.strip()
        or _CONTROL_RE.search(base_url)
        or _base_url_problem(base_url) is not None
    ):
        log_event(
            "provider_directory_entry_skipped",
            provider=provider_id,
            reason="invalid_base_url",
        )
        return None
    if protocol is not None and protocol not in _PROTOCOLS:
        log_event(
            "provider_directory_entry_skipped",
            provider=provider_id,
            reason="invalid_protocol",
        )
        return None
    env_var = row.get("env")
    if env_var is not None and (
        not isinstance(env_var, str) or not env_var.strip() or _CONTROL_RE.search(env_var)
    ):
        log_event(
            "provider_directory_entry_degraded",
            provider=provider_id,
            field="env",
            reason=type(env_var).__name__,
        )
        env_var = None
    return DirectoryEntry(
        id=provider_id,
        group=group,
        name=name.strip(),
        keywords=tuple(keywords),
        base_url=base_url,
        protocol=protocol,
        env_var=env_var.strip() if env_var is not None else None,
    )


def _resolve_entry(
    entry: DirectoryEntry, record: CatalogProvider | None
) -> DirectoryProvider | None:
    if record is not None:
        api_base, protocol = record.api_base, record.protocol
    else:
        api_base, protocol = entry.base_url, entry.protocol
        if api_base is None:
            api_base, protocol = load_provider_endpoints().get(entry.id, (None, None))
    if api_base is None:
        log_event(
            "provider_directory_entry_skipped", provider=entry.id, reason="missing_endpoint"
        )
        return None
    return DirectoryProvider(
        provider=CatalogProvider(
            id=entry.id,
            name=entry.name,
            api_base=api_base,
            protocol=str(protocol),
            env_var=(record.env_var if record is not None and record.env_var else entry.env_var),
            doc_url=record.doc_url if record is not None else None,
        ),
        group=entry.group,
        keywords=entry.keywords,
    )
