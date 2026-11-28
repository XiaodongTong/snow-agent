"""Search provider credentials for the built-in agent's WebSearch tool.

One ``search.yaml`` document in the Snow configuration directory (the
``SNOW_AGENT_CONFIG_DIR`` directory when set, otherwise ``~/.snow-agent``)
holds the user's search API keys:

.. code-block:: yaml

   default_provider: tavily
   providers:
     - id: tavily
       api_key: tvly-...
     - id: exa
       api_key_file: exa.key

Each provider entry carries exactly one of ``api_key`` (inline) or
``api_key_file`` (one plain key string); relative key paths resolve against
the document's directory. The same rules as ``models.yaml`` apply: keys never
enter the environment or logs, every write is serialised with an flock and
lands atomically with owner-only permissions, and the key files plus the
document itself (once it holds an inline key) are sensitive paths the
workspace file tools must refuse.

An entry whose id has no connected provider component
(:mod:`~snow_agent.core.search_providers`) is kept in the document but never
used for searching, so an older configuration still loads and ``remove``
can always clean it up.
"""

from __future__ import annotations

import fcntl
import os
import re
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .config import ConfigStore
from .errors import SnowError
from .logutil import log_event
from .search_providers import SEARCH_PROVIDERS

SEARCH_FILENAME = "search.yaml"
SEARCH_LOCK_FILENAME = "search.lock"

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")



@dataclass(frozen=True)
class SearchProviderEntry:
    """One configured provider whose component is connected.

    ``api_key_path`` is the key file, or the configuration document itself
    when the key is stored inline in ``api_key``.
    """

    id: str
    api_key_path: Path
    api_key: str | None = None


@dataclass(frozen=True)
class SearchConfig:
    """A parsed search.yaml document."""

    #: Connected and configured providers, in document order.
    entries: tuple[SearchProviderEntry, ...]
    #: The explicit ``default_provider`` (always one of ``entries``); ``None``
    #: means the default is implicit (the first entry).
    default_id: str | None
    config_path: Path
    #: Configured ids without a connected component; never used for searching.
    unknown_ids: tuple[str, ...] = ()
    #: Key files of every entry plus the document when it holds an inline key.
    sensitive_paths: tuple[Path, ...] = ()


def resolve_search_config_path(path: str | Path | None = None) -> Path:
    """The search.yaml location: explicit ``path``, else the config directory."""
    if path is not None:
        return Path(path)
    return ConfigStore().base_dir / SEARCH_FILENAME


def load_search_config(path: str | Path | None = None) -> SearchConfig:
    """Load and validate the search configuration; a missing file is empty.

    Key files are not touched here; only metadata is validated so listing
    works offline.
    """
    config_path = resolve_search_config_path(path)
    if not config_path.is_file():
        return SearchConfig((), None, config_path)
    try:
        text = config_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as err:
        raise _invalid(
            config_path,
            f"The search configuration file {config_path} is not valid UTF-8 text.",
            "Re-save the file as UTF-8, or remove it and configure a provider"
            " again with 'snow-agent agent search add'.",
        ) from err
    except OSError as err:
        raise _invalid(
            config_path,
            f"The search configuration file {config_path} could not be read.",
            "Check the file permissions, or remove it and configure a provider"
            " again with 'snow-agent agent search add'.",
        ) from err
    config = _parse_document(text, config_path)
    log_event(
        "agent_search_config_loaded",
        config_path=str(config_path),
        entry_count=len(config.entries),
    )
    return config


def effective_default(config: SearchConfig) -> str | None:
    """The provider WebSearch tries first: the explicit default, else the first entry."""
    if config.default_id is not None:
        return config.default_id
    return config.entries[0].id if config.entries else None


def read_search_key(entry: SearchProviderEntry) -> str:
    """Read ``entry``'s key at call time; it is returned to the caller only.

    Inline ``api_key`` values are used directly; otherwise the referenced
    file must contain one plain key string. Missing files, blank content and
    embedded newlines are rejected. The key is never logged, never written to
    the environment and never passed to a shell.
    """
    if entry.api_key is not None:
        return _checked_key(entry, entry.api_key.strip())
    key_path = entry.api_key_path
    try:
        raw = key_path.read_bytes()
    except FileNotFoundError as err:
        raise _key_error(entry, key_path, "does not exist") from err
    except OSError as err:
        raise _key_error(entry, key_path, "could not be read") from err
    try:
        key = raw.decode("utf-8").strip()
    except UnicodeDecodeError as err:
        raise _key_error(entry, key_path, "is not valid UTF-8 text") from err
    return _checked_key(entry, key)


def describe_search_providers(config: SearchConfig) -> list[dict[str, Any]]:
    """Display metadata for ``snow-agent agent search list``.

    Every connected provider appears in registration order with its
    configuration state and the effective default flag; key paths and key
    contents are never included.
    """
    configured = {entry.id: entry for entry in config.entries}
    default = effective_default(config)
    out: list[dict[str, Any]] = []
    for provider_id, provider in SEARCH_PROVIDERS.items():
        entry = configured.get(provider_id)
        out.append(
            {
                "id": provider_id,
                "name": provider.name,
                "doc_url": provider.key_url,
                "configured": entry is not None,
                "default": provider_id == default,
                "key_source": (
                    None if entry is None else "inline" if entry.api_key is not None else "file"
                ),
            }
        )
    return out


def sensitive_search_paths(path: str | Path | None = None) -> tuple[Path, ...]:
    """Protected paths of the search configuration; never raises.

    Used when a session starts: a broken configuration must not keep the
    agent from starting, yet whatever key material it may hold is still
    protected - an unparsable document protects the document itself.
    """
    config_path = resolve_search_config_path(path)
    if not config_path.is_file():
        return ()
    try:
        return load_search_config(config_path).sensitive_paths
    except SnowError:
        return _loose_sensitive_paths(config_path)


def save_search_provider(
    config_path: str | Path,
    provider_id: str,
    *,
    api_key: str | None = None,
    api_key_file: str | None = None,
) -> Path:
    """Add or update one provider's credential in search.yaml.

    An existing entry with the same id is replaced in place (so the order
    that decides the implicit default does not move); a new one is appended.
    When exactly one connected provider ends up configured and the document
    names no default, that provider becomes the default. The merged document
    is validated through the normal parser before anything touches the file.
    """
    entry: dict[str, Any] = {"id": provider_id}
    if api_key_file is not None:
        entry["api_key_file"] = api_key_file
    else:
        entry["api_key"] = api_key
    path = Path(config_path)
    with _mutate(path) as doc:
        providers = _provider_list(doc, path)
        merged = [item for item in providers if item.get("id") != provider_id]
        index = next(
            (position for position, item in enumerate(providers) if item.get("id") == provider_id),
            len(merged),
        )
        merged.insert(index, entry)
        doc["providers"] = merged
        if not isinstance(doc.get("default_provider"), str):
            _default_single(doc)
    log_event("agent_search_provider_saved", config_path=str(path), provider=provider_id)
    return path


def set_default_search_provider(config_path: str | Path, provider_id: str) -> Path:
    """Point ``default_provider`` at an already configured provider."""
    path = Path(config_path)
    with _mutate(path) as doc:
        if not any(item.get("id") == provider_id for item in _provider_list(doc, path)):
            raise _not_configured(provider_id)
        doc["default_provider"] = provider_id
    log_event("agent_search_default_set", config_path=str(path), provider=provider_id)
    return path


def remove_search_provider(config_path: str | Path, provider_id: str) -> dict[str, Any]:
    """Delete one provider entry and repair the default it may have held.

    Any configured id can be removed, including one without a connected
    component. When the removed provider was the default and exactly one
    connected provider remains, that one becomes the default; otherwise the
    default is dropped and the first remaining entry takes over implicitly.
    """
    path = Path(config_path)
    with _mutate(path) as doc:
        providers = _provider_list(doc, path)
        if not any(item.get("id") == provider_id for item in providers):
            raise _not_configured(provider_id, removing=True)
        doc["providers"] = [item for item in providers if item.get("id") != provider_id]
        if doc.get("default_provider") == provider_id:
            doc.pop("default_provider", None)
            _default_single(doc)
    config = load_search_config(path)
    log_event("agent_search_provider_removed", config_path=str(path), provider=provider_id)
    return {"removed": provider_id, "default_provider": effective_default(config)}


# ---- document handling --------------------------------------------------------


def _provider_list(doc: dict[str, Any], path: Path) -> list[dict[str, Any]]:
    raw = doc.get("providers")
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise _invalid(
            path,
            f"The top-level 'providers' in {path} must be a list of provider mappings.",
            "Rewrite 'providers' as a list of '- id: ...' entries, or remove the file"
            " and configure a provider again with 'snow-agent agent search add'.",
        )
    return raw


def _default_single(doc: dict[str, Any]) -> None:
    """Name the only connected provider as default when exactly one is configured."""
    connected = [
        item["id"]
        for item in doc.get("providers") or []
        if isinstance(item, dict)
        and isinstance(item.get("id"), str)
        and item["id"] in SEARCH_PROVIDERS
    ]
    if len(connected) == 1:
        doc["default_provider"] = connected[0]


@contextmanager
def _mutate(path: Path):
    """Read-modify-write the document under an flock; the write is validated."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _locked_yaml(path):
        doc = _read_for_merge(path)
        yield doc
        ordered: dict[str, Any] = {}
        existing_default = doc.get("default_provider")
        if isinstance(existing_default, str):
            ordered["default_provider"] = existing_default
        for key, value in doc.items():
            if key != "default_provider":
                ordered[key] = value
        text = yaml.safe_dump(
            ordered, sort_keys=False, allow_unicode=True, default_flow_style=False
        )
        _parse_document(text, path)  # validate before anything touches the file
        _atomic_write_yaml(path, text)


def _read_for_merge(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as err:
        raise _invalid(
            path,
            f"The search configuration file {path} could not be parsed.",
            "Fix or remove the YAML file, then retry with"
            " 'snow-agent agent search add'.",
        ) from err
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise _invalid(
            path,
            f"The search configuration {path} must be a YAML mapping.",
            "Start the file with 'providers:' and indent each entry below it.",
        )
    return dict(loaded)


def _parse_document(text: str, config_path: Path) -> SearchConfig:
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as err:
        raise _invalid(
            config_path,
            f"The search configuration file {config_path} is not valid YAML.",
            "Fix the YAML syntax, or remove the file and configure a provider"
            " again with 'snow-agent agent search add'.",
        ) from err
    if doc is None:
        return SearchConfig((), None, config_path)
    if not isinstance(doc, dict):
        raise _invalid(
            config_path,
            f"The search configuration {config_path} must be a YAML mapping.",
            "Start the file with 'providers:' and indent each entry below it.",
        )
    raw = doc.get("providers")
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise _invalid(
            config_path,
            f"The top-level 'providers' in {config_path} must be a list.",
            "Write each provider as one '- id: ...' item of the 'providers' list.",
        )
    entries: list[SearchProviderEntry] = []
    unknown: list[str] = []
    sensitive: list[Path] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        entry = _parse_entry(item, index, config_path, seen)
        if entry.id in SEARCH_PROVIDERS:
            entries.append(entry)
        else:
            unknown.append(entry.id)
        sensitive.append(entry.api_key_path)
    default = _parse_default(doc, config_path, seen)
    return SearchConfig(
        entries=tuple(entries),
        default_id=default,
        config_path=config_path,
        unknown_ids=tuple(unknown),
        sensitive_paths=tuple(dict.fromkeys(sensitive)),
    )


def _parse_entry(
    raw: object, index: int, config_path: Path, seen: set[str]
) -> SearchProviderEntry:
    if not isinstance(raw, dict):
        raise _invalid(
            config_path,
            f"Entry {index} of the 'providers' list in {config_path} must be a YAML mapping.",
            "Write the entry as '- id: ...' with 'api_key' or 'api_key_file' below it.",
            entry_index=index,
        )
    provider_id = raw.get("id")
    if not isinstance(provider_id, str) or _ID_RE.match(provider_id) is None:
        raise _invalid(
            config_path,
            f"The 'id' of provider entry {index} in {config_path} must be a short slug"
            f" (letters, digits, '.', '_' or '-'), got {provider_id!r}.",
            "Set 'id' to a provider id from 'snow-agent agent search list'.",
            entry_index=index,
        )
    if provider_id in seen:
        raise _invalid(
            config_path,
            f"Duplicate search provider id {provider_id!r} in {config_path}.",
            f"Keep one entry for {provider_id!r} and remove the other.",
            entry_index=index,
        )
    seen.add(provider_id)
    has_inline_key = raw.get("api_key") is not None
    has_key_file = raw.get("api_key_file") is not None
    if has_inline_key == has_key_file:
        raise _invalid(
            config_path,
            f"Search provider {provider_id!r} in {config_path} sets"
            f" {'both' if has_inline_key else 'neither'} 'api_key' and 'api_key_file'.",
            "Keep exactly one: 'api_key: <key>' or 'api_key_file: <path>'.",
            provider=provider_id,
        )
    if has_inline_key:
        key = raw["api_key"]
        if not isinstance(key, str) or not key.strip() or _CONTROL_RE.search(key):
            raise _invalid(
                config_path,
                f"The 'api_key' of search provider {provider_id!r} in {config_path} must"
                " be a single-line non-empty string.",
                "Set 'api_key' to the provider key, or switch to 'api_key_file'.",
                provider=provider_id,
            )
        # Inline keys live inside search.yaml itself: pointing the sensitive
        # path at the document keeps the workspace tools from reading the key.
        return SearchProviderEntry(provider_id, config_path, api_key=key)
    key_file = raw["api_key_file"]
    if not isinstance(key_file, str) or not key_file or _CONTROL_RE.search(key_file):
        raise _invalid(
            config_path,
            f"The 'api_key_file' of search provider {provider_id!r} in {config_path}"
            " must be a non-empty path string without control characters.",
            "Set 'api_key_file' to a file holding the provider key.",
            provider=provider_id,
        )
    return SearchProviderEntry(provider_id, _resolve_key_path(config_path, key_file))


def _parse_default(doc: dict[str, Any], config_path: Path, seen: set[str]) -> str | None:
    raw_default = doc.get("default_provider")
    if raw_default is None:
        return None
    if not isinstance(raw_default, str) or not raw_default:
        raise _invalid(
            config_path,
            f"The top-level 'default_provider' in {config_path} must be a provider id.",
            "Set 'default_provider' to the 'id' of one configured provider, or remove it.",
        )
    if raw_default not in SEARCH_PROVIDERS:
        raise _invalid(
            config_path,
            f"The 'default_provider' {raw_default!r} in {config_path} is not a supported"
            f" search provider; supported ids are: {', '.join(SEARCH_PROVIDERS)}.",
            "Set 'default_provider' to a supported provider id, or remove the field.",
        )
    if raw_default not in seen:
        raise _invalid(
            config_path,
            f"The 'default_provider' {raw_default!r} in {config_path} has no entry"
            " in the 'providers' list.",
            f"Configure it with 'snow-agent agent search add --provider {raw_default}',"
            " or remove the field.",
        )
    return raw_default


def _resolve_key_path(config_path: Path, value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = config_path.parent / path
    if not path.is_absolute():
        path = path.absolute()
    return path


def _loose_sensitive_paths(config_path: Path) -> tuple[Path, ...]:
    """Protected paths of a document that failed validation."""
    protected: list[Path] = [config_path]
    try:
        doc = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return tuple(protected)
    items = doc.get("providers") if isinstance(doc, dict) else None
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        key_file = item.get("api_key_file")
        if isinstance(key_file, str) and key_file and "\x00" not in key_file:
            protected.append(_resolve_key_path(config_path, key_file))
    return tuple(dict.fromkeys(protected))


@contextmanager
def _locked_yaml(path: Path):
    """Serialise search.yaml writes across processes with an flock."""
    fd = os.open(path.parent / SEARCH_LOCK_FILENAME, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _atomic_write_yaml(path: Path, text: str) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
        dir_fd = os.open(path.parent, os.O_RDONLY)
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


def _invalid(config_path: Path, message: str, next_step: str, **details: Any) -> SnowError:
    payload: dict[str, Any] = {"config_path": str(config_path)}
    payload.update({key: value for key, value in details.items() if value is not None})
    return SnowError(
        "search_config_invalid", message, next_steps=(next_step,), details=payload
    )


def _not_configured(provider_id: str, *, removing: bool = False) -> SnowError:
    steps = (
        ("Run 'snow-agent agent search list' to see the configured providers.",)
        if removing
        else (
            f"Configure it with 'snow-agent agent search add --provider {provider_id}"
            " --api-key-stdin'.",
            "Run 'snow-agent agent search list' to see configured providers.",
        )
    )
    return SnowError(
        "search_provider_not_configured",
        f"Search provider {provider_id!r} has no configured credential.",
        next_steps=steps,
        details={"provider": provider_id},
    )


def _checked_key(entry: SearchProviderEntry, key: str) -> str:
    if not key:
        raise _key_error(entry, entry.api_key_path, "is blank")
    if "\n" in key or "\r" in key or _CONTROL_RE.search(key):
        raise _key_error(entry, entry.api_key_path, "is not a single-line string")
    return key


def _key_error(entry: SearchProviderEntry, key_path: Path, reason: str) -> SnowError:
    return SnowError(
        "search_api_key_invalid",
        f"The search API key of provider {entry.id!r} {reason}.",
        next_steps=(
            f"Fix the inline 'api_key' or the key file {key_path} named by search"
            f" provider {entry.id!r} in the search.yaml file.",
        ),
        details={"provider": entry.id},
    )


__all__ = [
    "SEARCH_FILENAME",
    "SearchConfig",
    "SearchProviderEntry",
    "describe_search_providers",
    "effective_default",
    "load_search_config",
    "read_search_key",
    "remove_search_provider",
    "resolve_search_config_path",
    "save_search_provider",
    "sensitive_search_paths",
    "set_default_search_provider",
]
