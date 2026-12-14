"""Unit tests for task-level model selection and the normalized catalogs.

Covers the selection dataclass rules (structure, per-agent acceptance,
persistence, fingerprint input), the pure catalog parsers against recorded
native output shapes, and the adapter-side composition/validation helpers.
Adapter launch argv with a selection is pinned end to end by the delegation
loop tests (``tests/test_delegation_selection_argv.py``).
"""

from __future__ import annotations

import json

import pytest

from snow_agent.core.errors import SnowError
from snow_agent.core.model_catalog import (
    build_opencode_catalog,
    claude_static_catalog,
    opencode_default,
    parse_antigravity_catalog,
    parse_codex_catalog,
    parse_cursor_catalog,
    parse_opencode_listing,
    parse_opencode_model_list,
    parse_opencode_models_verbose,
    parse_zcode_catalog,
    split_flat_model_id,
    zcode_catalog,
)
from snow_agent.core.model_selection import (
    ModelSelection,
    list_model_label,
    read_selection,
    validate_for_agent,
    validate_structure,
    write_selection,
)

# ---- selection dataclass ---------------------------------------------------------


def test_empty_selection_is_the_default_everywhere() -> None:
    empty = ModelSelection.from_params()
    assert empty.is_empty()
    assert empty.canonical() == ""
    assert json.dumps(empty.to_json()) == "{}"


def test_from_params_strips_and_rejects_dirty_values() -> None:
    assert ModelSelection.from_params(model=" gpt-6.1-sol ").model == "gpt-6.1-sol"
    # direct construction bypasses the cleaning; validation still rejects it
    with pytest.raises(SnowError) as err:
        validate_structure(ModelSelection(model=" gpt-6.1-sol"))
    assert err.value.code == "invalid_model_selection"


def test_zcode_accepts_model_and_rejects_other_selection_fields() -> None:
    validate_for_agent("zcode", ModelSelection())
    validate_for_agent("zcode", ModelSelection(model="GLM-5.4"))
    for selection in (
        ModelSelection(reasoning="high"),
        ModelSelection(fast=True),
        ModelSelection(provider="bigmodel"),
        ModelSelection(model="GLM-5.4", reasoning="high"),
    ):
        with pytest.raises(SnowError) as err:
            validate_for_agent("zcode", selection)
        assert err.value.code == "model_option_unsupported"


def test_provider_only_for_codex_and_opencode() -> None:
    validate_for_agent("codex", ModelSelection(provider="openrouter"))
    validate_for_agent("opencode", ModelSelection(provider="zai"))
    for agent in ("claude-code", "antigravity", "cursor"):
        with pytest.raises(SnowError) as err:
            validate_for_agent(agent, ModelSelection(provider="zai"))
        assert err.value.code == "model_option_unsupported"


def test_fast_only_for_codex_and_cursor() -> None:
    validate_for_agent("codex", ModelSelection(fast=True))
    validate_for_agent("cursor", ModelSelection(model="grok-4.7", fast=True))
    for agent in ("opencode", "claude-code", "antigravity"):
        with pytest.raises(SnowError) as err:
            validate_for_agent(agent, ModelSelection(fast=True))
        assert err.value.code == "model_option_unsupported"


def test_cursor_needs_a_base_model_for_strength_and_fast() -> None:
    with pytest.raises(SnowError) as err:
        validate_for_agent("cursor", ModelSelection(reasoning="high"))
    assert err.value.code == "model_option_unsupported"
    with pytest.raises(SnowError) as err:
        validate_for_agent("cursor", ModelSelection(fast=True))
    assert err.value.code == "model_option_unsupported"
    validate_for_agent("cursor", ModelSelection(model="grok-4.7", reasoning="high", fast=True))


def test_selection_round_trips_through_the_task_directory(tmp_path) -> None:
    write_selection(tmp_path, ModelSelection())
    assert not (tmp_path / "model-selection.json").exists()  # empty writes nothing
    selection = ModelSelection(
        provider="zai", model="glm-5.3", reasoning="high", fast=False
    )
    write_selection(tmp_path, selection)
    assert read_selection(tmp_path) == selection
    corrupt = tmp_path / "model-selection.json"
    corrupt.write_text("{not json", encoding="utf-8")
    assert read_selection(tmp_path).is_empty()


def test_list_model_label_formats_known_pins_only() -> None:
    assert list_model_label(
        {"agent": "codex", "model_selection_request": {"model": "gpt-6.2-sol", "reasoning": "high"}}
    ) == "gpt-6.2-sol (high)"
    assert list_model_label(
        {"agent": "codex", "model_selection_request": {"model": "gpt-6.2-sol"}}
    ) == "gpt-6.2-sol"
    assert list_model_label(
        {"agent": "cursor", "model_selection_request": {"reasoning": "high", "fast": True}}
    ) == "reasoning=high"
    assert list_model_label(
        {"agent": "codex", "model_selection_request": {"provider": "openai", "fast": True}}
    ) is None
    assert list_model_label({"agent": "codex"}) is None
    assert list_model_label({"agent": "codex", "model_selection_request": "bad"}) is None
    assert list_model_label(
        {"agent": "zcode", "model_selection": {"model": "GLM-5.3-Flash", "reasoning": "high"},
         "model_selection_request": {"model": "ignored"}}
    ) == "GLM-5.3-Flash (high)"
    assert list_model_label({"agent": "zcode"}) is None
    assert list_model_label(
        {"agent": "codex", "model_selection_request": {"model": "  ", "reasoning": " low "}}
    ) == "reasoning=low"


def test_canonical_selection_feeds_the_idempotency_fingerprint() -> None:
    plain = ModelSelection(model="gpt-6.1-sol").canonical()
    with_fast = ModelSelection(model="gpt-6.1-sol", fast=True).canonical()
    assert plain != with_fast
    assert json.loads(with_fast) == {"model": "gpt-6.1-sol", "fast": True}


# ---- catalog parsers ---------------------------------------------------------------

CODEX_CATALOG = {
    "models": [
        {
            "slug": "gpt-6.2-sol",
            "display_name": "GPT-6.2-Sol",
            "default_reasoning_level": "medium",
            "supported_reasoning_levels": [
                {"effort": "low"},
                {"effort": "medium"},
                {"effort": "high"},
            ],
            "additional_speed_tiers": ["fast"],
            "visibility": "list",
        },
        {
            "slug": "gpt-reserve",
            "default_reasoning_level": "medium",
            "supported_reasoning_levels": [{"effort": "high"}],
            "visibility": "hide",
        },
    ]
}


def test_codex_catalog_parser_filters_hidden_and_keeps_fast() -> None:
    parsed = parse_codex_catalog(
        CODEX_CATALOG, {"model": "gpt-6.2-sol", "model_reasoning_effort": "high"}
    )
    assert parsed["agent"] == "codex"
    assert parsed["source"] == "cli-catalog"
    assert parsed["provider_mode"] == "optional"
    assert parsed["fast_supported"] is True
    models = parsed["providers"][0]["models"]
    assert [entry["model"] for entry in models] == ["gpt-6.2-sol"]
    entry = models[0]
    assert entry["reasoning"] == ["low", "medium", "high"]
    assert entry["default_reasoning"] == "medium"
    assert entry["fast"] is True
    assert parsed["default"] == {
        "provider": None,
        "model": "gpt-6.2-sol",
        "reasoning": "high",
    }


def test_codex_catalog_without_config_default_has_none() -> None:
    parsed = parse_codex_catalog({"models": []}, None)
    assert parsed["default"] is None
    assert parsed["providers"][0]["models"] == []


OPENCODE_LISTING = """opencode-go/glm-5.3
{
  "id": "glm-5.3",
  "providerID": "opencode-go",
  "variants": {
    "low": {"reasoningEffort": "low"},
    "high": {"reasoningEffort": "high"}
  }
}
zai/glm-5.3
{
  "id": "glm-5.3",
  "providerID": "zai",
  "variants": {}
}
"""


def test_opencode_parser_groups_by_provider_and_reads_variants() -> None:
    entries = parse_opencode_models_verbose(OPENCODE_LISTING)
    assert set(entries) == {"opencode-go/glm-5.3", "zai/glm-5.3"}
    parsed = build_opencode_catalog(
        entries, opencode_default("zai/glm-5.3"), source_command="opencode models --verbose"
    )
    assert parsed["provider_mode"] == "required"
    assert parsed["fast_supported"] is False
    assert parsed["source_command"] == "opencode models --verbose"
    assert [group["provider"] for group in parsed["providers"]] == ["opencode-go", "zai"]
    zai = parsed["providers"][1]
    assert zai["models"][0]["reasoning"] == []  # empty variants = no choices
    go = parsed["providers"][0]
    assert go["models"][0]["reasoning"] == ["high", "low"]
    assert parsed["default"] == {"provider": "zai", "model": "glm-5.3"}


def test_opencode_parser_tolerates_unparsable_blocks() -> None:
    entries = parse_opencode_models_verbose("broken/model\n{not json\nother/model\n{}\n")
    assert set(entries) == {"other/model"}


def test_opencode_listing_keeps_composite_ids_only() -> None:
    listing = "opencode-go/glm-5.3\nzai/glm-5.3\n\nTip: run opencode auth login\nInvalid\n"
    assert parse_opencode_listing(listing) == ["opencode-go/glm-5.3", "zai/glm-5.3"]


def test_opencode_model_list_keeps_ids_and_variant_keys_only() -> None:
    """The native payload carries provider credentials; only ids survive."""
    payload = {
        "location": {"directory": "/home/user"},
        "data": [
            {
                "id": "muse-ember-1.1-free",
                "providerID": "opencode",
                "settings": {"apiKey": "sk-not-for-snow", "baseURL": "https://example.invalid"},
                "variants": [
                    {"id": "low", "settings": {"reasoningEffort": "low"}},
                    {"id": "max", "settings": {"reasoningEffort": "max"}},
                ],
            },
            {"id": "no-variants", "providerID": "opencode-go"},
            {"id": 7, "providerID": "bad"},
            "junk",
        ],
    }
    entries = parse_opencode_model_list(payload)
    assert entries == {
        "opencode/muse-ember-1.1-free": {"variants": ["low", "max"]},
        "opencode-go/no-variants": {"variants": []},
    }
    assert parse_opencode_model_list({"data": None}) == {}
    catalog = build_opencode_catalog(entries, None, source_command="opencode api model.list")
    assert "sk-not-for-snow" not in json.dumps(catalog)


def test_opencode_catalog_lists_models_the_variant_source_does_not_know() -> None:
    """A model in ``opencode models`` without variants still launches without one."""
    entries = {"zai/glm-5.3": {}, "opencode-go/glm-5.3": {"variants": ["high"]}}
    catalog = build_opencode_catalog(
        entries, {"provider": "zai", "model": "glm-5.3"}, source_command="opencode models"
    )
    assert [group["provider"] for group in catalog["providers"]] == ["opencode-go", "zai"]
    assert catalog["providers"][0]["models"][0]["reasoning"] == ["high"]
    assert catalog["providers"][1]["models"][0]["reasoning"] == []


AGY_LISTING = (
    "Fetching available models...\n"
    "gemini-3.8-flash-low\tGemini 3.8 Flash (Low)\n"
    "gemini-3.8-flash\tGemini 3.8 Flash\n"
    "gemini-pro-orchestrator-neon\tOrchestrator (Neon)\n"
)


def test_antigravity_parser_keeps_flat_ids_with_effort_metadata() -> None:
    parsed = parse_antigravity_catalog(AGY_LISTING)
    assert parsed["agent"] == "antigravity"
    assert parsed["provider_mode"] == "none"
    assert parsed["fast_supported"] is False
    models = parsed["providers"][0]["models"]
    assert models[0]["model"] == "gemini-3.8-flash-low"
    assert models[0]["base"] == "gemini-3.8-flash"
    assert models[0]["reasoning"] == ["low"]
    assert models[1]["model"] == "gemini-3.8-flash"
    assert "reasoning" not in models[1]  # base id without a strength suffix
    assert "base" not in models[2]  # a non-suffixed id keeps no base metadata


CURSOR_LISTING = (
    "Available models\n\n"
    "auto - Auto (default)\n"
    "grok-4.7-low - Grok 4.7 Low\n"
    "grok-4.7-low-fast - Grok 4.7 Low Fast\n"
    "composer-2.5 - Composer 2.5 (current)\n"
    "claude-4-sonnet-thinking - Claude Sonnet 4 Thinking\n"
    "Tip: use --model <id> (or /model <id> in interactive mode) to switch.\n"
)


def test_cursor_parser_reads_fast_and_current_markers() -> None:
    parsed = parse_cursor_catalog(CURSOR_LISTING)
    assert parsed["agent"] == "cursor"
    assert parsed["provider_mode"] == "none"
    assert parsed["fast_supported"] is True
    models = {entry["model"]: entry for entry in parsed["providers"][0]["models"]}
    assert "auto" in models and "grok-4.7-low" in models
    assert models["grok-4.7-low-fast"]["fast"] is True
    assert models["grok-4.7-low"]["reasoning"] == ["low"]
    assert "reasoning" not in models["claude-4-sonnet-thinking"]
    assert parsed["default"] == {"provider": None, "model": "composer-2.5"}


@pytest.mark.parametrize(
    "listing",
    [
        "Default model: grok-4.7\nAvailable models:\n  - grok-4.7\n  - grok-4.6\n",
        "Available models:\n  * grok-4.7 (default)\n  - grok-4.6\n",
    ],
)
def test_grok_bullet_catalog_preserves_default_and_policy(listing: str) -> None:
    parsed = parse_cursor_catalog(f"You are using XAI_API_KEY.\n\n{listing}")
    assert parsed["native_default"] == parsed["default"] == {"provider": None, "model": "grok-4.7"}
    assert parsed["fast_supported"] is False
    assert [(row["model"], row["policy"]) for row in parsed["providers"][0]["models"]] == [
        ("grok-4.7", "allow"),
        ("grok-4.6", "deny"),
    ]


def test_grok_launch_uses_native_effort_and_requires_live_model(
    fake_grok_bin, tmp_path, monkeypatch
):
    from snow_agent.adapters.cursor import CursorAdapter
    from snow_agent.core.agent_adapters import AgentStartSpec, catalog_for

    adapter = CursorAdapter()
    cwd = tmp_path / "workspace"
    cwd.mkdir()
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    selection = ModelSelection(model="grok-4.7", reasoning="high")
    spec = AgentStartSpec(cwd, task_dir, "plan", {}, selection=selection)
    argv = adapter._argv(spec)
    assert argv[0] == str(fake_grok_bin / "grok")
    assert argv[argv.index("--model") + 1] == "grok-4.7"
    assert argv[argv.index("--reasoning-effort") + 1] == "high"
    assert "--always-approve" in argv
    assert argv[-3:] == ["--add-dir", str(task_dir), "plan"]
    assert "--add-dir" not in adapter._argv(spec, session_id="same-session")
    assert "--add-dir" not in adapter._argv(
        AgentStartSpec(cwd, cwd / "tasks", "plan", {}, selection=selection)
    )
    for agent in ("cursor", "grok", "grok-build"):
        assert catalog_for(agent)["agent"] == agent

    spec.selection = ModelSelection(model="grok-4.7", reasoning="high", fast=True)
    with pytest.raises(SnowError, match="currently offers no fast tier") as fast_error:
        adapter._argv(spec)
    assert fast_error.value.code == "agent_model_invalid"

    spec.selection = ModelSelection(model="composer-2.5")
    with pytest.raises(SnowError, match="not in the account catalog") as model_error:
        adapter._argv(spec)
    assert model_error.value.code == "agent_model_invalid"

    config = tmp_path / "grok-config.json"
    monkeypatch.setenv("SNOW_FAKE_CURSOR_CONFIG", str(config))
    config.write_text(json.dumps({"probe": {"catalog_models": False}}))
    with pytest.raises(SnowError) as catalog_error:
        adapter._argv(spec)
    assert catalog_error.value.code == "agent_catalog_unavailable"


def test_claude_static_catalog_reports_the_documented_surface() -> None:
    parsed = claude_static_catalog("MiniMax-M3")
    assert parsed["source"] == "static-help"
    assert parsed["provider_mode"] == "none"
    assert parsed["fast_supported"] is False
    aliases = parsed["providers"][0]["models"]
    assert [entry["model"] for entry in aliases] == ["fable", "opus", "sonnet", "haiku"]
    assert aliases[0]["reasoning"] == ["low", "medium", "high", "xhigh", "max"]
    assert parsed["default"] == {
        "provider": None,
        "model": "MiniMax-M3",
        "reasoning": None,
    }


def _zcode_snapshot(**overrides):
    base = {
        "family": "bigmodel",
        "account_status": "logged_in",
        "connection": {
            "kind": "individual-coding-plan",
            "connected": True,
            "status": "connected",
        },
        "desktop_default": {
            "provider_id": "account:bigmodel-individual-coding-plan",
            "model_id": "GLM-5.3",
            "reasoning": "high",
        },
        "builtin": {
            "start_plan_models": ["GLM-5.3-Flash", "GLM-5.2", "GLM-5-Turbo"],
            "individual_coding_plan_models": ["GLM-5.3", "GLM-5.3-Flash"],
            "team_coding_plan_models": ["GLM-5.3", "GLM-5.3-Flash"],
            "template_models": ["GLM-5.3", "GLM-5.3-Flash"],
        },
        "start_plan": {
            "status": "available",
            "models": ["GLM-5.3-Flash"],
            "reason": None,
        },
    }
    base.update(overrides)
    return base


def test_zcode_catalog_groups_start_plan_and_coding_plan_with_confirmed_default() -> None:
    parsed = parse_zcode_catalog(_zcode_snapshot())
    assert parsed["agent"] == "zcode"
    assert parsed["source"] == "account-plan"
    assert parsed["provider_mode"] == "none"
    assert parsed["fast_supported"] is False
    assert parsed["account"]["family"] == "bigmodel"
    assert parsed["account"]["coding_plan_connection"] == "individual-coding-plan"

    start, coding = parsed["providers"]
    assert start["plan"] == "start-plan"
    assert start["label"] == "Start Plan"
    assert start["provider"] == "account:bigmodel-start-plan"
    assert start["source"] == "live-entitlement"
    assert start["availability"] == "available"
    assert [m["model"] for m in start["models"]] == ["GLM-5.3-Flash"]
    assert start["known_models"] == ["GLM-5.3-Flash", "GLM-5.2", "GLM-5-Turbo"]

    assert coding["plan"] == "individual-coding-plan"
    assert coding["label"] == "Coding Plan (Individual)"
    assert coding["provider"] == "account:bigmodel-individual-coding-plan"
    assert coding["source"] == "builtin-catalog"
    assert coding["availability"] == "connected"
    assert [m["model"] for m in coding["models"]] == ["GLM-5.3", "GLM-5.3-Flash"]

    assert parsed["default"] == {
        "plan": "start-plan",
        "label": "Start Plan",
        "provider": "account:bigmodel-start-plan",
        "model": "GLM-5.3-Flash",
        "reasoning": "high",
        "status": "confirmed",
        "availability": "available",
    }


def test_zcode_catalog_supports_other_start_plan_models_and_zai_team_coding_plan() -> None:
    parsed = parse_zcode_catalog(
        _zcode_snapshot(
            family="zai",
            connection={
                "kind": "team-coding-plan",
                "connected": True,
                "status": "connected",
            },
            start_plan={"status": "available", "models": ["GLM-5.2", "GLM-5-Turbo"], "reason": None},
        )
    )
    start, coding = parsed["providers"]
    assert start["provider"] == "account:zai-start-plan"
    assert [m["model"] for m in start["models"]] == ["GLM-5.2", "GLM-5-Turbo"]
    assert coding["provider"] == "account:zai-team-coding-plan"
    assert coding["label"] == "Coding Plan (Team)"
    assert [m["model"] for m in coding["models"]] == ["GLM-5.3", "GLM-5.3-Flash"]
    assert all(item["policy"] == "deny" for item in start["models"])
    assert parsed["default"]["plan"] == "team-coding-plan"
    assert parsed["default"]["model"] == "GLM-5.3-Flash"
    assert parsed["default"]["status"] == "confirmed"


@pytest.mark.parametrize("start_status", ["expired", "no_entitlement"])
def test_zcode_catalog_falls_back_default_to_connected_coding_plan(start_status: str) -> None:
    parsed = parse_zcode_catalog(
        _zcode_snapshot(
            start_plan={"status": start_status, "models": [], "reason": start_status},
        )
    )
    start, coding = parsed["providers"]
    assert parsed["source"] == "account-plan"
    assert start["availability"] == start_status
    assert start["models"] == []
    assert start["known_models"] == ["GLM-5.3-Flash", "GLM-5.2", "GLM-5-Turbo"]
    assert coding["availability"] == "connected"
    assert [m["model"] for m in coding["models"]] == ["GLM-5.3", "GLM-5.3-Flash"]
    assert parsed["default"]["plan"] == "individual-coding-plan"
    assert parsed["default"]["provider"] == "account:bigmodel-individual-coding-plan"
    assert parsed["default"]["model"] == "GLM-5.3-Flash"
    assert parsed["default"]["status"] == "confirmed"


def test_zcode_catalog_entitlement_unknown_never_shows_desktop_last_as_confirmed_default() -> None:
    for sp_status, account_status in (
        ("query_failed", "logged_in"),
        ("account_unavailable", "not_logged_in"),
    ):
        parsed = parse_zcode_catalog(
            _zcode_snapshot(
                account_status=account_status,
                start_plan={"status": sp_status, "models": None, "reason": sp_status},
            )
        )
        assert parsed["source"] == "builtin-catalog"
        start, coding = parsed["providers"]
        assert start["availability"] == sp_status
        assert start["models"] == []
        assert start["known_models"] == ["GLM-5.3-Flash", "GLM-5.2", "GLM-5-Turbo"]
        assert [m["model"] for m in coding["models"]] == ["GLM-5.3", "GLM-5.3-Flash"]
        assert "fallback" not in parsed["default"]
        if sp_status == "query_failed":
            assert parsed["default"]["status"] == "confirmed"
            assert parsed["default"]["plan"] == "individual-coding-plan"
            assert parsed["default"]["model"] == "GLM-5.3-Flash"
        else:
            assert parsed["default"]["status"] == "unknown"
            assert parsed["default"]["model"] is None
            assert parsed["default"]["availability"] == sp_status


def test_zcode_catalog_connection_missing_still_shows_known_models() -> None:
    parsed = parse_zcode_catalog(
        _zcode_snapshot(
            connection={"kind": None, "connected": False, "status": "connection_missing"},
            start_plan={"status": "no_entitlement", "models": [], "reason": "no_active_plan"},
        )
    )
    _, coding = parsed["providers"]
    assert coding["availability"] == "connection_missing"
    assert coding["models"] == []
    assert coding["known_models"] == ["GLM-5.3", "GLM-5.3-Flash"]
    assert parsed["default"]["status"] == "unavailable"
    assert parsed["default"]["model"] is None
    assert parsed["default"]["availability"] == "no_usable_plan"


def test_zcode_catalog_does_not_treat_template_or_candidates_as_authorized() -> None:
    parsed = parse_zcode_catalog(
        _zcode_snapshot(
            builtin={
                "start_plan_models": ["candidate-only-model"],
                "individual_coding_plan_models": [],
                "team_coding_plan_models": ["team-alt-model"],
                "template_models": ["template-only-model"],
            },
            start_plan={"status": "no_entitlement", "models": [], "reason": "no_active_plan"},
        )
    )
    start, coding = parsed["providers"]
    assert start["models"] == []
    assert start["known_models"] == ["candidate-only-model"]
    assert coding["models"] == []
    assert coding["known_models"] == []
    assert "template-only-model" not in json.dumps(parsed)
    assert parsed["default"]["status"] == "unavailable"
    assert parsed["default"]["model"] is None


def test_zcode_individual_policy_order_and_team_desktop_order() -> None:
    builtin = {
        "start_plan_models": ["candidate-only-model"],
        "individual_coding_plan_models": ["GLM-5.3", "GLM-5.4", "GLM-5.3-Flash"],
        "team_coding_plan_models": ["GLM-5.4", "GLM-5.3", "GLM-5.3-Flash"],
        "template_models": ["template-only-model"],
    }
    individual = parse_zcode_catalog(
        _zcode_snapshot(
            builtin=builtin,
            desktop_default={
                "provider_id": "account:bigmodel-individual-coding-plan",
                "model_id": "GLM-5.3-Flash",
                "reasoning": "max",
            },
            start_plan={"status": "no_entitlement", "models": [], "reason": "no_active_plan"},
        )
    )
    assert individual["default"]["plan"] == "individual-coding-plan"
    assert individual["default"]["model"] == "GLM-5.4"
    assert individual["default"]["reasoning"] == "high"
    denied = next(
        item for item in individual["providers"][1]["models"] if item["model"] == "GLM-5.3"
    )
    assert denied["policy"] == "deny" and denied["allowed"] is False
    assert individual["providers"][1]["allowed_models"] == ["GLM-5.4", "GLM-5.3-Flash"]
    assert "template-only-model" not in json.dumps(individual)

    team = parse_zcode_catalog(
        _zcode_snapshot(
            builtin=builtin,
            connection={"kind": "team-coding-plan", "connected": True, "status": "connected"},
            desktop_default={
                "provider_id": "account:bigmodel-team-coding-plan",
                "model_id": "GLM-5.3-Flash",
                "reasoning": "max",
            },
            start_plan={"status": "no_entitlement", "models": [], "reason": "no_active_plan"},
        )
    )
    assert team["default"]["model"] == "GLM-5.3-Flash"
    assert team["default"]["reasoning"] == "max"
    denied_desktop = parse_zcode_catalog(
        _zcode_snapshot(
            builtin=builtin,
            connection={"kind": "team-coding-plan", "connected": True, "status": "connected"},
            desktop_default={
                "provider_id": "account:bigmodel-team-coding-plan",
                "model_id": "GLM-5.3",
                "reasoning": "max",
            },
            start_plan={"status": "no_entitlement", "models": [], "reason": "no_active_plan"},
        )
    )
    assert denied_desktop["default"]["model"] == "GLM-5.4"
    assert denied_desktop["default"]["reasoning"] == "high"


def test_zcode_quota_exhausted_grant_is_not_the_default() -> None:
    parsed = parse_zcode_catalog(
        _zcode_snapshot(
            desktop_default={
                "provider_id": "account:bigmodel-individual-coding-plan",
                "model_id": "GLM-5.3",
                "reasoning": "high",
            },
            start_plan={
                "status": "quota_exhausted",
                "models": ["GLM-5.3-Flash"],
                "usable_models": [],
                "reason": "quota_exhausted",
                "quota_refreshes_at": 4000,
            },
        )
    )
    start = parsed["providers"][0]
    assert start["availability"] == "quota_exhausted"
    assert start["models"][0]["model"] == "GLM-5.3-Flash"
    assert start["models"][0]["usable"] is False
    assert "4000" in start["availability_detail"]
    assert parsed["default"]["plan"] == "individual-coding-plan"
    assert parsed["default"]["model"] == "GLM-5.3-Flash"
    assert parsed["default"]["status"] == "confirmed"


def test_zcode_catalog_empty_fallback_remains_structured() -> None:
    parsed = zcode_catalog()
    assert parsed["agent"] == "zcode"
    assert parsed["source"] == "builtin-catalog"
    assert parsed["fast_supported"] is False
    assert len(parsed["providers"]) == 2
    assert parsed["default"]["status"] == "unknown"
    assert parsed["default"]["model"] is None


# ---- flat id decomposition ------------------------------------------------------------


def test_split_flat_model_id_decomposes_suffixes() -> None:
    assert split_flat_model_id("grok-4.7-high-fast") == ("grok-4.7", "high", True)
    assert split_flat_model_id("gpt-5.3-codex-xhigh") == ("gpt-5.3-codex", "xhigh", False)
    assert split_flat_model_id("composer-2.5") == ("composer-2.5", None, False)
    assert split_flat_model_id("claude-4-sonnet-thinking") == (
        "claude-4-sonnet-thinking",
        None,
        False,
    )
    assert split_flat_model_id("deepseek-v41-flash-1017-none") == (
        "deepseek-v41-flash-1017",
        "none",
        False,
    )


# ---- adapter composition helpers ------------------------------------------------------


def test_cursor_composes_flat_ids_from_parts() -> None:
    from snow_agent.adapters.cursor import composed_model_id

    base = ModelSelection(model="grok-4.7")
    assert composed_model_id(base) == "grok-4.7"
    assert composed_model_id(ModelSelection(model="grok-4.7", reasoning="high")) == (
        "grok-4.7-high"
    )
    assert composed_model_id(ModelSelection(model="grok-4.7", fast=True)) == "grok-4.7-fast"
    assert composed_model_id(
        ModelSelection(model="grok-4.7", reasoning="low", fast=True)
    ) == "grok-4.7-low-fast"
    # a suffixed id passes through verbatim; conflicting parts are rejected
    assert composed_model_id(ModelSelection(model="grok-4.7-low")) == "grok-4.7-low"
    assert composed_model_id(ModelSelection(model="grok-4.7-low-fast")) == "grok-4.7-low-fast"
    with pytest.raises(SnowError) as err:
        composed_model_id(ModelSelection(model="grok-4.7-low", reasoning="high"))
    assert err.value.code == "agent_model_invalid"
    with pytest.raises(SnowError):
        composed_model_id(ModelSelection(model="grok-4.7-low", fast=True))


def test_antigravity_rejects_conflicting_effort_precedence() -> None:
    from snow_agent.adapters.antigravity import selection_args

    args = selection_args(ModelSelection(model="gemini-3.8-flash-low"))
    assert args == ["--model", "gemini-3.8-flash-low"]
    args = selection_args(ModelSelection(model="gemini-3.8-flash", reasoning="low"))
    assert args == ["--model", "gemini-3.8-flash", "--effort", "low"]
    with pytest.raises(SnowError) as err:
        selection_args(ModelSelection(model="gemini-3.8-flash-low", reasoning="high"))
    assert err.value.code == "agent_model_invalid"
    with pytest.raises(SnowError):
        selection_args(ModelSelection(model="gemini-3.8-flash", reasoning="ultra"))


def test_codex_selection_args_use_config_overrides() -> None:
    from snow_agent.adapters.codex import selection_args

    args = selection_args(
        ModelSelection(provider="openrouter", model="gpt-6.1-sol", reasoning="high", fast=True)
    )
    assert args == [
        "-c",
        "model_provider='openrouter'",
        "-m",
        "gpt-6.1-sol",
        "-c",
        "model_reasoning_effort='high'",
        "-c",
        "service_tier='priority'",
    ]
    assert selection_args(ModelSelection()) == []


def test_opencode_selection_args_compose_provider_model() -> None:
    from snow_agent.adapters.opencode import selection_args

    assert selection_args(ModelSelection(model="zai/glm-5.3")) == ["-m", "zai/glm-5.3"]
    assert selection_args(ModelSelection(provider="zai", model="glm-5.3")) == [
        "-m",
        "zai/glm-5.3",
    ]
    # 2.x takes the reasoning strength as a #variant suffix on the model id
    assert selection_args(
        ModelSelection(provider="zai", model="glm-5.3", reasoning="high")
    ) == ["-m", "zai/glm-5.3#high"]
    # a CLI whose help still lists --variant (1.x) keeps the separate flag
    assert selection_args(
        ModelSelection(provider="zai", model="glm-5.3", reasoning="high"),
        variant_flag=True,
    ) == ["-m", "zai/glm-5.3", "--variant", "high"]


def test_claude_selection_args_map_to_model_and_effort() -> None:
    from snow_agent.adapters.claude_code import selection_args

    assert selection_args(ModelSelection(model="sonnet", reasoning="low")) == [
        "--model",
        "sonnet",
        "--effort",
        "low",
    ]
    assert selection_args(ModelSelection()) == []


# ---- executor version skew -------------------------------------------------------


def test_submit_detects_an_executor_that_ignored_the_selection(
    monkeypatch, snow_config, tmp_path
) -> None:
    """A pre-selection executor drops the params and answers without the field."""
    from snow_agent.core import services

    def fake_remote_call(host, op, params):
        assert op == "submit"
        return {  # a task view from an older daemon: no model_selection_request
            "task_id": "t-old",
            "state": "queued",
            "queue_position": 0,
            "project": str(tmp_path),
        }

    monkeypatch.setattr(services.delegation, "remote_call", fake_remote_call)
    with pytest.raises(SnowError) as err:
        services.submit_delegation(
            cwd=str(tmp_path), agent="codex", task="plan", model="gpt-6.1-sol"
        )
    assert err.value.code == "executor_model_selection_unsupported"
    assert err.value.details["task_id"] == "t-old"
    # without a selection the same response is accepted as before
    result = services.submit_delegation(cwd=str(tmp_path), agent="codex", task="plan")
    assert result["task_id"] == "t-old"
