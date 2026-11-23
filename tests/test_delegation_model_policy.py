"""Delegation model policy: data-driven choice, submit rejection and Cursor launch."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from copy import deepcopy
from pathlib import Path

import pytest

from snow_agent.core.delegation_model_policy import (
    available_standards,
    choose_zcode_free,
    choose_zcode_plan,
    decide_cursor_auto,
    decide_cursor_explicit,
    load_policy,
    structural_cursor,
    zcode_key,
)
from snow_agent.core.errors import SnowError
from snow_agent.core.model_catalog import parse_cursor_catalog, parse_zcode_catalog
from snow_agent.core.model_selection import ModelSelection, read_selection, validate_for_agent

CURSOR_LINES = """Available models

auto - Auto (current)
grok-4.5-low - Grok 4.5 Low
cursor-grok-4.6-high - Grok 4.6 High
composer-2.5-fast - Composer 2.5 Fast
composer-2.5 - Composer 2.5
grok-4.7-high-fast - Grok 4.7 High Fast
grok-4.7-high - Grok 4.7 High
claude-4-sonnet-thinking - Claude Sonnet
Tip: use --model <id> to switch.
"""


def _ids(listing: str = CURSOR_LINES) -> list[str]:
    parsed = parse_cursor_catalog(listing)
    return [entry["model"] for entry in parsed["providers"][0]["models"]]


def test_cursor_catalog_separates_native_rows_allowed_rows_and_launch_default() -> None:
    parsed = parse_cursor_catalog(CURSOR_LINES)
    labels = {entry["model"]: entry["policy"] for entry in parsed["providers"][0]["models"]}
    assert labels["auto"] == "deny"
    assert labels["grok-4.5-low"] == "deny"
    assert labels["cursor-grok-4.6-high"] == "deny"
    assert labels["composer-2.5-fast"] == "deny"
    assert labels["composer-2.5"] == "allow"
    assert labels["grok-4.7-high"] == "allow"
    assert labels["grok-4.7-high-fast"] == "explicit"
    assert labels["claude-4-sonnet-thinking"] == "deny"
    assert parsed["native_default"] == {"provider": None, "model": "auto"}
    assert parsed["default"] == {"provider": None, "model": "composer-2.5"}
    assert parsed["policy_version"] == 1


def test_cursor_keeps_compliant_standard_and_drops_fast_without_an_explicit_request() -> None:
    ids = _ids(
        "grok-4.7-high - Grok (current)\n"
        "grok-4.7-high-fast - Grok Fast\n"
        "composer-2.5 - Composer\n"
    )
    assert decide_cursor_auto("grok-4.7-high", ids).model == "grok-4.7-high"
    assert decide_cursor_auto("GROK-4.7-HIGH-FAST", ids).model == "grok-4.7-high"
    assert decide_cursor_auto("composer-2.5-fast", ids).model == "composer-2.5"
    assert decide_cursor_auto("auto", ids).model == "composer-2.5"
    assert decide_cursor_auto("cursor-grok-4.5-low", ["cursor-grok-4.5-low", "grok-4.7"]).model == (
        "grok-4.7"
    )


def test_cursor_explicit_fast_and_banned_models() -> None:
    ids = _ids()
    assert decide_cursor_explicit("grok-4.7-high-fast", ids).model == "grok-4.7-high-fast"
    assert structural_cursor("grok-4.7-high").ok is True
    missing = decide_cursor_explicit("grok-4.7-low-fast", ["grok-4.7-high", "composer-2.5"])
    assert missing.ok is False and missing.code == "agent_model_invalid"
    for banned in ("composer-2.5-fast", "grok-4.5-low", "grok-4.6", "auto", "claude-4-sonnet"):
        decision = structural_cursor(banned)
        assert decision.ok is False and decision.code == "model_policy_rejected"
        with pytest.raises(SnowError) as err:
            validate_for_agent("cursor", ModelSelection(model=banned))
        assert err.value.code == "model_policy_rejected"
        assert err.value.details["alternatives"]
    validate_for_agent("cursor", ModelSelection(model="grok-4.7", reasoning="high", fast=True))
    validate_for_agent("cursor", ModelSelection(model="composer-2.5", reasoning="high"))


def test_policy_data_changes_rank_fast_authorization_and_free_order() -> None:
    ranked = deepcopy(load_policy())
    for rule in ranked["cursor"]["models"]:
        if rule["id"] == "composer-2.5":
            rule["rank"] = 9
            rule["fast"] = "explicit"
        if rule["id"] == "grok-4.7":
            rule["rank"] = 1
    ids = ["auto", "composer-2.5", "grok-4.7", "composer-2.5-fast"]
    assert decide_cursor_auto("auto", ids, ranked).model == "grok-4.7"
    assert structural_cursor("composer-2.5-fast", ranked).ok is True
    assert structural_cursor("composer-2.5-fast").ok is False

    swapped = deepcopy(load_policy())
    swapped["zcode"]["plans"]["start-plan"]["rank"] = ["GLM-5.3-Flash", "GLM-5.4"]
    live = ["GLM-5.4", "glm-5.3-flash"]
    assert choose_zcode_free(live) == "GLM-5.4"
    assert choose_zcode_free(live, swapped) == "glm-5.3-flash"
    opened = deepcopy(load_policy())
    opened["zcode"]["plans"]["individual-coding-plan"]["prefer"] = ["GLM-5.3", "GLM-5.3-Flash"]
    assert choose_zcode_plan(
        ["GLM-5.3", "GLM-5.3-Flash"], "bigmodel", "individual-coding-plan", None, opened
    ) == "GLM-5.3-Flash"
    assert choose_zcode_plan(
        ["GLM-5.3"], "bigmodel", "team-coding-plan", None
    ) is None
    assert decide_cursor_auto("grok-4.8", ["grok-4.8", "composer-2.5"]).model == "composer-2.5"
    assert structural_cursor("grok-4.8").ok is False
    assert zcode_key("GLM-5.3") != zcode_key("GLM-5.3-Flash")


def test_zcode_catalog_default_matches_ranked_grants() -> None:
    both = parse_zcode_catalog(
        {
            "family": "bigmodel",
            "account_status": "logged_in",
            "connection": {
                "kind": "individual-coding-plan",
                "connected": True,
                "status": "connected",
            },
            "builtin": {
                "start_plan_models": ["GLM-5.4", "GLM-5.3-Flash"],
                "individual_coding_plan_models": ["GLM-5.4", "GLM-5.3", "GLM-5.3-Flash"],
                "team_coding_plan_models": ["GLM-5.3"],
            },
            "start_plan": {
                "status": "available",
                "models": ["GLM-5.3-Flash", "GLM-5.4"],
                "usable_models": ["GLM-5.3-Flash", "GLM-5.4"],
            },
        }
    )
    assert both["default"]["model"] == "GLM-5.4"
    flash_only = parse_zcode_catalog(
        {
            "family": "bigmodel",
            "account_status": "logged_in",
            "connection": {
                "kind": "individual-coding-plan",
                "connected": True,
                "status": "connected",
            },
            "builtin": {
                "start_plan_models": ["GLM-5.4", "GLM-5.3-Flash"],
                "individual_coding_plan_models": ["GLM-5.4", "GLM-5.3-Flash"],
                "team_coding_plan_models": [],
            },
            "start_plan": {
                "status": "available",
                "models": ["GLM-5.3-Flash"],
                "usable_models": ["GLM-5.3-Flash"],
            },
        }
    )
    assert flash_only["default"]["plan"] == "start-plan"
    assert flash_only["default"]["model"] == "GLM-5.3-Flash"
    only_denied = parse_zcode_catalog(
        {
            "family": "bigmodel",
            "account_status": "logged_in",
            "connection": {
                "kind": "individual-coding-plan",
                "connected": True,
                "status": "connected",
            },
            "builtin": {
                "start_plan_models": [],
                "individual_coding_plan_models": ["GLM-5.3"],
                "team_coding_plan_models": ["GLM-5.3"],
            },
            "start_plan": {"status": "no_entitlement", "models": []},
        }
    )
    assert only_denied["default"]["model"] is None
    assert only_denied["default"]["availability"] == "no_compliant_model"
    assert available_standards(["composer-2.5", "grok-4.5"]) == ["composer-2.5"]


def test_cursor_launch_uses_standard_model_and_records_it(fake_cursor_bin, tmp_path, monkeypatch):
    from snow_agent.adapters.cursor import CursorAdapter
    from snow_agent.core.agent_adapters import AgentStartSpec

    config = tmp_path / "cfg"
    task = config / "tasks" / "t-policy"
    task.mkdir(parents=True)
    fake_cfg = tmp_path / "cursor-fake.json"
    fake_cfg.write_text(json.dumps({
        "projects": {str(tmp_path): {"implement_steps": ["noop"]}},
    }))
    monkeypatch.setenv("SNOW_FAKE_CURSOR_CONFIG", str(fake_cfg))
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config))
    monkeypatch.setenv("SNOW_TASK_ID", "t-policy")
    spec = AgentStartSpec(cwd=tmp_path, task_dir=task, prompt="ping", env={})
    adapter = CursorAdapter()
    argv = adapter._argv(spec)
    assert argv[argv.index("--model") + 1] == "composer-2.5"
    assert read_selection(task).model == "composer-2.5"
    proc = subprocess.run(
        argv, cwd=tmp_path, capture_output=True, text=True, timeout=15, env=os.environ.copy()
    )
    assert proc.returncode == 0, proc.stderr
    event = json.loads(proc.stdout.splitlines()[0])
    assert event["subtype"] == "init"
    assert event["model"] == "composer-2.5"
    again = adapter._argv(
        AgentStartSpec(
            cwd=tmp_path, task_dir=task, prompt="ping", env={}, selection=read_selection(task)
        )
    )
    assert again[again.index("--model") + 1] == "composer-2.5"

    fast = AgentStartSpec(
        cwd=tmp_path,
        task_dir=task,
        prompt="ping",
        env={},
        selection=ModelSelection(model="grok-4.7", reasoning="high", fast=True),
    )
    fast_argv = adapter._argv(fast)
    assert fast_argv[fast_argv.index("--model") + 1] == "grok-4.7-high-fast"
    fast_proc = subprocess.run(
        fast_argv, cwd=tmp_path, capture_output=True, text=True, timeout=15, env=os.environ.copy()
    )
    assert json.loads(fast_proc.stdout.splitlines()[0])["model"] == "grok-4.7-high-fast"
    with pytest.raises(SnowError) as err:
        adapter._argv(
            AgentStartSpec(
                cwd=tmp_path,
                task_dir=task,
                prompt="ping",
                env={},
                selection=ModelSelection(model="grok-4.5-low"),
            )
        )
    assert err.value.code == "model_policy_rejected"


def test_zcode_runtime_policy_matches_python_choices() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required")
    helper = Path(__file__).resolve().parents[1] / "src/snow_agent/adapters/zcode_runtime.mjs"
    program = """
import { pathToFileURL } from 'node:url';
const runtime = await import(pathToFileURL(process.env.POLICY_RUNTIME));
const policy = runtime.loadDelegationPolicy();
const swapped = structuredClone(policy);
swapped.zcode.plans['start-plan'].rank = ['GLM-5.3-Flash', 'GLM-5.4'];
const out = {
  both: runtime.chooseStartPlanModel(['GLM-5.3-Flash', 'GLM-5.4'], null, policy),
  flash: runtime.chooseStartPlanModel(['GLM-5.3-Flash'], null, policy),
  swapped: runtime.chooseStartPlanModel(['GLM-5.4', 'GLM-5.3-Flash'], null, swapped),
  individual: runtime.chooseCodingPlanModel(
    ['GLM-5.3', 'GLM-5.4', 'GLM-5.3-Flash'], 'bigmodel', 'individual-coding-plan',
    {providerId: 'account:bigmodel-individual-coding-plan', modelId: 'GLM-5.3'}, null, policy),
  team: runtime.chooseCodingPlanModel(
    ['GLM-5.4', 'GLM-5.3', 'GLM-5.3-Flash'], 'bigmodel', 'team-coding-plan',
    {providerId: 'account:bigmodel-team-coding-plan', modelId: 'GLM-5.3-Flash'}, null, policy),
  deniedDesktop: runtime.chooseCodingPlanModel(
    ['GLM-5.3', 'GLM-5.3-Flash'], 'bigmodel', 'team-coding-plan',
    {providerId: 'account:bigmodel-team-coding-plan', modelId: 'GLM-5.3'}, null, policy),
  only53: runtime.chooseCodingPlanModel(
    ['GLM-5.3'], 'bigmodel', 'individual-coding-plan', null, null, policy),
};
try {
  runtime.chooseCodingPlanModel(
    ['GLM-5.3', 'GLM-5.3-Flash'], 'bigmodel', 'individual-coding-plan', null, 'GLM-5.3', policy);
  out.pinned = null;
} catch (error) {
  out.pinned = error.code;
}
console.log(JSON.stringify(out));
"""
    proc = subprocess.run(
        [node, "--input-type=module", "-e", program],
        capture_output=True, text=True, timeout=15,
        env={**os.environ, "POLICY_RUNTIME": str(helper)},
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload == {
        "both": "GLM-5.4",
        "flash": "GLM-5.3-Flash",
        "swapped": "GLM-5.3-Flash",
        "individual": "GLM-5.4",
        "team": "GLM-5.3-Flash",
        "deniedDesktop": "GLM-5.3-Flash",
        "only53": None,
        "pinned": "model_policy_rejected",
    }
    assert choose_zcode_free(["GLM-5.3-Flash", "GLM-5.4"]) == payload["both"]
    assert choose_zcode_plan(
        ["GLM-5.3", "GLM-5.4", "GLM-5.3-Flash"],
        "bigmodel",
        "individual-coding-plan",
        {"provider_id": "account:bigmodel-individual-coding-plan", "model_id": "GLM-5.3"},
    ) == payload["individual"]
