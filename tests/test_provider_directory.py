"""Offline tests for the bundled curated provider directory.

Everything runs against the bundled ``provider_directory.yaml`` (or files
injected through ``load_directory``'s ``path`` argument); no network
access, no catalog cache required.
"""

from __future__ import annotations

import io
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
import yaml

from snow_agent.core import provider_directory
from snow_agent.core.provider_catalog import ProviderCatalog
from snow_agent.core.provider_directory import (
    DIRECTORY_GROUPS,
    DirectoryProvider,
    curated_providers,
    extended_providers,
    load_directory,
    resolve_directory_provider,
)

BUNDLED_PATH = Path(provider_directory.__file__).with_name(provider_directory.DIRECTORY_FILENAME)


@contextmanager
def _capture_logs() -> Iterator[io.StringIO]:
    """Capture snow_agent INFO logs and yield the stream."""
    logger = logging.getLogger("snow_agent")
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    old_level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        yield stream
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)


# ---- bundled rows -----------------------------------------------------------------


def test_every_bundled_row_resolves_offline_to_endpoint_and_env() -> None:
    entries = load_directory()
    assert entries
    providers = {item.provider.id: item for item in curated_providers(None)}
    assert set(providers) == {entry.id for entry in entries}
    for resolved in providers.values():
        assert resolved.provider.api_base.startswith("https://")
        assert resolved.provider.protocol in {"openai", "anthropic"}
        assert resolved.provider.env_var


def test_rows_come_out_grouped_in_directory_groups_order() -> None:
    entries = load_directory()
    raw = yaml.safe_load(BUNDLED_PATH.read_text(encoding="utf-8"))
    assert isinstance(raw, dict) and isinstance(raw.get("providers"), list)
    group_indices = [DIRECTORY_GROUPS.index(item.group) for item in entries]
    assert group_indices == sorted(group_indices)  # groups never interleave
    assert {item.group for item in entries} == set(DIRECTORY_GROUPS)
    # Within a group the bundled file order is preserved (stable sort).
    for group in DIRECTORY_GROUPS:
        yaml_ids = [row["id"] for row in raw["providers"] if row.get("group") == group]
        assert [item.id for item in entries if item.group == group] == yaml_ids


# ---- endpoint resolution order -----------------------------------------------------


def test_valid_catalog_record_wins_endpoint_but_never_the_name() -> None:
    catalog = ProviderCatalog(
        {
            "zhipuai": {
                "name": "SpaceXSI",
                "api": "https://catalog.example/anthropic",
                "doc": "https://docs.example",
                "env": ["CATALOG_KEY"],
            }
        }
    )
    resolved = resolve_directory_provider("zhipuai", catalog)
    assert resolved is not None
    assert resolved.provider.api_base == "https://catalog.example/anthropic"
    assert resolved.provider.protocol == "anthropic"
    assert resolved.provider.name == "Zhipu AI (GLM)"  # directory name wins
    assert resolved.provider.doc_url == "https://docs.example"
    assert resolved.provider.env_var == "CATALOG_KEY"
    # A catalog record without env falls back to the row's own env.
    minimal = ProviderCatalog({"deepseek": {"name": "Whatever", "api": "https://d.example/v1"}})
    deepseek = resolve_directory_provider("deepseek", minimal)
    assert deepseek is not None
    assert deepseek.provider.api_base == "https://d.example/v1"
    assert deepseek.provider.env_var == "DEEPSEEK_API_KEY"


def test_row_base_url_used_when_catalog_has_no_record() -> None:
    resolved = resolve_directory_provider("deepseek", None)
    assert resolved is not None
    assert resolved.provider.api_base == "https://api.deepseek.com"
    assert resolved.provider.protocol == "openai"
    assert resolved.provider.doc_url is None


def test_bundled_endpoint_table_is_the_last_resort() -> None:
    # openai carries no base_url in its directory row, yet resolves offline.
    resolved = resolve_directory_provider("openai", None)
    assert resolved is not None
    assert resolved.provider.api_base == "https://api.openai.com/v1"
    assert resolved.provider.protocol == "openai"
    assert resolved.provider.name == "OpenAI"
    assert resolved.provider.env_var == "OPENAI_API_KEY"
    groq = resolve_directory_provider("groq", None)
    assert groq is not None
    assert groq.provider.api_base == "https://api.groq.com/openai/v1"
    assert groq.group == "platform"
    assert resolve_directory_provider("not-in-the-directory", None) is None


def test_anthropic_protocol_row_resolves_with_its_own_endpoint() -> None:
    resolved = resolve_directory_provider("minimax-cn", None)
    assert resolved is not None
    assert resolved.provider.api_base == "https://api.minimax.cn/anthropic/v1"
    assert resolved.provider.protocol == "anthropic"


# ---- matching ----------------------------------------------------------------------


def test_directory_provider_matches_name_id_and_keywords() -> None:
    providers = {item.provider.id: item for item in curated_providers(None)}
    zhipu: DirectoryProvider = providers["zhipuai"]
    assert zhipu.matches("zhipu")  # id
    assert zhipu.matches("zhipu ai")  # display name (caller passes folded needle)
    assert zhipu.matches("chatglm")  # keyword
    assert zhipu.matches("智谱".casefold())  # Chinese keyword
    assert zhipu.matches("")  # empty needle matches everything
    assert not zhipu.matches("openrouter")
    xai = providers["xai"]
    assert xai.matches("grok")  # keyword, not the id


def test_extended_providers_needle_catalog_and_exclusions() -> None:
    catalog = ProviderCatalog(
        {
            "relay-one": {"name": "Relay One", "api": "https://relay.example/v1"},
            "zhipu": {"name": "Zhipu GLM", "api": "https://open.bigmodel.cn/api/paas/v4"},
        }
    )
    assert extended_providers(catalog, "", exclude=[]) == []  # empty needle
    assert extended_providers(catalog, "   ", exclude=[]) == []  # whitespace only
    assert extended_providers(None, "relay", exclude=[]) == []  # no catalog
    hits = extended_providers(catalog, "relay", exclude=[])
    assert [item.id for item in hits] == ["relay-one"]
    # Name matching is case-insensitive.
    assert [item.id for item in extended_providers(catalog, "GLM", exclude=[])] == ["zhipu"]
    # Curated (or any) ids in exclude never come back.
    assert extended_providers(catalog, "relay", exclude=["relay-one"]) == []
    assert extended_providers(catalog, "zhipu", exclude=["zhipu"]) == []
    assert extended_providers(catalog, "absent-needle", exclude=[]) == []


# ---- fault tolerance ---------------------------------------------------------------


def test_unreadable_or_invalid_file_degrades_to_empty(tmp_path: Path) -> None:
    damaged = tmp_path / "damaged.yaml"
    damaged.write_text("providers:\n\t- id: x\n", encoding="utf-8")
    cases = [
        (tmp_path / "missing.yaml", "unreadable"),
        (damaged, "yaml_error"),
        (tmp_path / "not-a-mapping.yaml", "list"),
        (tmp_path / "providers-int.yaml", "int"),
        (tmp_path / "providers-dict.yaml", "dict"),
    ]
    (tmp_path / "not-a-mapping.yaml").write_text("- a\n- b\n", encoding="utf-8")
    (tmp_path / "providers-int.yaml").write_text("providers: 42\n", encoding="utf-8")
    (tmp_path / "providers-dict.yaml").write_text("providers:\n  a: b\n", encoding="utf-8")
    for path, reason in cases:
        with _capture_logs() as logs:
            assert load_directory(path) == ()
        captured = logs.getvalue()
        assert "provider_directory_invalid" in captured, reason
        assert f'"reason": "{reason}"' in captured


def test_invalid_rows_are_skipped_and_valid_rows_survive(tmp_path: Path) -> None:
    path = tmp_path / "directory.yaml"
    path.write_text(
        "providers:\n"
        "  - id: ok-row\n"
        "    group: china\n"
        "    name: OK\n"
        "    base_url: https://ok.example/v1\n"
        "    protocol: openai\n"
        "    env: OK_KEY\n"
        "  - group: china\n"
        "    name: Missing Id\n"
        "  - id: bad id\n"
        "    group: china\n"
        "    name: Bad Id\n"
        "  - id: unknown-group\n"
        "    group: galaxy\n"
        "    name: Bad Group\n"
        "  - id: nameless\n"
        "    group: global\n"
        "  - id: bad-base\n"
        "    group: global\n"
        "    name: Bad Base\n"
        "    base_url: http://plain.example/v1\n"
        "    protocol: openai\n"
        "  - id: bad-protocol\n"
        "    group: global\n"
        "    name: Bad Protocol\n"
        "    base_url: https://p.example/v1\n"
        "    protocol: gemini\n"
        "  - id: half-endpoint\n"
        "    group: global\n"
        "    name: Half\n"
        "    base_url: https://h.example/v1\n"
        "  - id: other-half\n"
        "    group: global\n"
        "    name: Other Half\n"
        "    protocol: openai\n"
        "  - id: degraded-env\n"
        "    group: platform\n"
        "    name: Degraded\n"
        "    base_url: https://e.example/v1\n"
        "    protocol: openai\n"
        "    env: [not, a, string]\n"
        "  - id: dup\n"
        "    group: platform\n"
        "    name: First\n"
        "    base_url: https://first.example/v1\n"
        "    protocol: openai\n"
        "  - id: dup\n"
        "    group: platform\n"
        "    name: Second\n"
        "    base_url: https://second.example/v1\n"
        "    protocol: openai\n",
        encoding="utf-8",
    )
    with _capture_logs() as logs:
        entries = load_directory(path)
    # Display order: china rows first, then platform rows; duplicate id keeps
    # the first row.
    assert [(item.id, item.name) for item in entries] == [
        ("ok-row", "OK"),
        ("degraded-env", "Degraded"),
        ("dup", "First"),
    ]
    dup = entries[2]
    assert dup.base_url == "https://first.example/v1"
    assert entries[1].env_var is None  # degraded env survives as None
    captured = logs.getvalue()
    assert '"provider": "bad id"' in captured
    assert '"reason": "invalid_provider_id"' in captured
    assert '"provider": "unknown-group"' in captured
    assert '"reason": "invalid_group"' in captured
    assert '"provider": "nameless"' in captured
    assert '"reason": "invalid_name"' in captured
    assert '"provider": "bad-base"' in captured
    assert '"reason": "invalid_base_url"' in captured
    assert '"provider": "bad-protocol"' in captured
    assert '"reason": "invalid_protocol"' in captured
    assert captured.count('"reason": "incomplete_endpoint"') == 2
    assert '"provider": "degraded-env"' in captured
    assert "provider_directory_entry_degraded" in captured
    assert '"field": "env"' in captured


def test_all_invalid_rows_yield_no_entries(tmp_path: Path) -> None:
    path = tmp_path / "directory.yaml"
    path.write_text("providers:\n  - group: china\n", encoding="utf-8")
    with _capture_logs():
        assert load_directory(path) == ()


def test_default_directory_is_cached_per_process() -> None:
    first = load_directory()
    assert load_directory() is first
    # Injecting a damaged file via path must not clobber the default cache.
    assert load_directory(Path("/nonexistent/directory.yaml")) == ()
    assert load_directory() is first


def test_curated_providers_rejects_unusable_catalog_rows() -> None:
    # A catalog record for a curated id that carries no usable endpoint
    # (here: a non-mapping record) degrades to the row's own facts.
    catalog = ProviderCatalog({"deepseek": ["not", "a", "record"]})
    resolved = resolve_directory_provider("deepseek", catalog)
    assert resolved is not None
    assert resolved.provider.api_base == "https://api.deepseek.com"


# ---- typing sanity for the wizard's view ------------------------------------------


def test_directory_provider_exposes_group_and_keywords() -> None:
    providers = {item.provider.id: item for item in curated_providers(None)}
    openrouter = providers["openrouter"]
    assert openrouter.group == "platform"
    assert openrouter.keywords == ("router",)
    qwen = providers["alibaba-cn"]
    assert any(keyword == "通义千问" for keyword in qwen.keywords)
    assert qwen.matches("通义千问".casefold())


@pytest.mark.parametrize(
    ("provider_id", "group"),
    [
        ("deepseek", "china"),
        ("openai", "global"),
        ("openrouter", "platform"),
    ],
)
def test_curated_provider_metadata(provider_id: str, group: str) -> None:
    resolved = resolve_directory_provider(provider_id, None)
    assert resolved is not None
    assert resolved.group == group
    assert resolved.provider.id == provider_id
