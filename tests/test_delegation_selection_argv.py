"""End-to-end model-selection delegation tests.

Real daemon, workers and store against the scripted fake agents; the fake
catalogs live in the fake config so the adapters' catalog validation passes.
Pins: the submitted selection is persisted and reported, the launch argv of
start and resume rounds carries the composed native flags, unknown values are
rejected against the live catalog before any agent spawn, and an empty
selection keeps the pinned default argv untouched.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

import _agent_matrix as matrix
import test_delegation_loop as loop
from _agent_matrix import JsonlAgentHarness
from snow_agent.core import delegation
from snow_agent.core.errors import SnowError
from snow_agent.core.model_selection import ModelSelection
from snow_agent.core.services import delegate_models
from snow_agent.core.task_store import TaskStore

pytestmark = [pytest.mark.e2e, pytest.mark.e2e_delegation]

CODEX_CATALOG = {
    "models": [
        {
            "slug": "gpt-6.1-sol",
            "display_name": "GPT-6.1-Sol",
            "default_reasoning_level": "medium",
            "supported_reasoning_levels": [
                {"effort": "low"},
                {"effort": "medium"},
                {"effort": "high"},
            ],
            "additional_speed_tiers": ["fast"],
            "visibility": "list",
        },
        {"slug": "gpt-6-luna", "default_reasoning_level": "medium",
         "supported_reasoning_levels": [{"effort": "low"}], "visibility": "list"},
    ]
}


@pytest.fixture
def harness(
    tmp_path: Path, fake_codex_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> loop.Harness:
    """The codex loop deployment with a fixed fake account catalog."""
    config_dir = loop.make_short_config_dir("snow-sel-")
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_dir))
    loop.inject_fast_test_timings(monkeypatch)
    workdir = tmp_path / "delegation"
    workdir.mkdir()
    instance = loop.Harness(config_dir, workdir)
    instance.config["catalog"] = CODEX_CATALOG
    instance._write_config()
    instance.argv_dump_path = workdir / "fake-codex-argv-dump.txt"
    os.environ["SNOW_FAKE_CODEX_ARGV_DUMP"] = str(instance.argv_dump_path)
    instance.start_daemon()
    yield instance
    instance.stop_daemon()
    shutil.rmtree(config_dir, ignore_errors=True)


def codex_argv_lines(harness: loop.Harness) -> list[list[str]]:
    path = harness.argv_dump_path
    if not path or not path.exists():
        return []
    return [
        eval(line, {"__builtins__": {}}, {})  # noqa: S307 - test-controlled file
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_codex_selection_applied_on_start_and_resume_rounds(
    harness: loop.Harness, tmp_path: Path
) -> None:
    repo = loop.make_repo(tmp_path / "repo")
    harness.add_project(repo)
    submitted = harness.submit(
        repo,
        provider="zai",
        model="gpt-6.1-sol",
        reasoning="high",
        fast=True,
        idempotency_key="sel-1",
    )
    assert submitted["model_selection_request"] == {
        "provider": "zai",
        "model": "gpt-6.1-sol",
        "reasoning": "high",
        "fast": True,
    }
    final = harness.wait_for(submitted["task_id"], "completed")
    assert final["model_selection_request"]["model"] == "gpt-6.1-sol"

    lines = codex_argv_lines(harness)
    assert len(lines) == 2  # implement start + resumed commit round
    selection_argv = [
        "-c", "model_provider='zai'",
        "-m", "gpt-6.1-sol",
        "-c", "model_reasoning_effort='high'",
        "-c", "service_tier='priority'",
    ]
    assert lines[0][:10] == ["exec", "--json", *selection_argv]
    assert lines[0][10] == "--dangerously-bypass-approvals-and-sandbox"
    assert lines[0][-1] == "-"
    session = matrix.fake_session_id(harness.store(), submitted["task_id"])
    assert lines[1][:12] == ["exec", "resume", session, "--json", *selection_argv]
    assert lines[1][-1] == "-"


def test_codex_selection_rejected_against_catalog_before_spawn(
    harness: loop.Harness, tmp_path: Path
) -> None:
    repo = loop.make_repo(tmp_path / "repo")
    harness.add_project(repo)
    submitted = harness.submit(repo, model="no-such-model")
    harness.wait_for(submitted["task_id"], "failed")
    shown = harness.show(submitted["task_id"])
    assert shown["error"]["code"] == "agent_model_invalid"
    assert "no-such-model" in shown["error"]["message"]
    assert codex_argv_lines(harness) == []  # no agent round ever spawned
    assert subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True
    ).stdout == ""


def test_task_defaults_advance_on_rejection_and_process_failure(harness, tmp_path):
    repo = loop.make_repo(tmp_path / "repo")
    harness.add_project(repo, implement_steps=["fail", "report"])
    (harness.store().base_dir / "config.yaml").write_text(
        "task_config:\n  codex:\n"
        "    - {model: missing}\n"
        "    - {provider: first, model: gpt-6-luna}\n"
        "    - {provider: second, model: gpt-6.1-sol, effort: high, fast: true}\n"
    )
    submitted = harness.submit(repo)
    final = harness.wait_for(submitted["task_id"], "completed")
    assert final["model_selection_request"] == {
        "provider": "second", "model": "gpt-6.1-sol", "reasoning": "high", "fast": True,
    }
    lines = codex_argv_lines(harness)
    assert [line[line.index("-m") + 1] for line in lines] == [
        "gpt-6-luna", "gpt-6.1-sol", "gpt-6.1-sol",
    ]
    assert all("model_provider='second'" in line for line in lines[1:])
    assert len(harness.store().steps_for(submitted["task_id"], kind="model_fallback")) == 2


def test_preflight_can_reach_third_candidate_and_keep_it(harness, tmp_path):
    repo = loop.make_repo(tmp_path / "repo")
    (repo / "draft.md").write_text("existing draft")
    harness.add_project(repo, preflight_steps=["fail", "fail", "commit_pending"])
    (harness.config_dir / "config.yaml").write_text(
        "task_config:\n  codex:\n"
        "    - {provider: first, model: gpt-6-luna}\n"
        "    - {provider: second, model: gpt-6-luna}\n"
        "    - {provider: third, model: gpt-6.1-sol}\n"
    )
    final = harness.wait_for(harness.submit(repo)["task_id"], "completed")
    assert final["model_selection_request"]["provider"] == "third"
    lines = codex_argv_lines(harness)
    assert len(lines) == 5
    assert all("model_provider='third'" in line for line in lines[2:])


def test_codex_default_rounds_stay_flag_free(
    harness: loop.Harness, tmp_path: Path
) -> None:
    """Without a selection the pinned argv contract is unchanged."""
    repo = loop.make_repo(tmp_path / "repo")
    harness.add_project(repo)
    submitted = harness.submit(repo)
    harness.wait_for(submitted["task_id"], "completed")
    assert "model_selection_request" not in harness.show(submitted["task_id"])
    lines = codex_argv_lines(harness)
    assert len(lines) == 2
    assert lines[0][:2] == ["exec", "--json"]
    assert "--dangerously-bypass-approvals-and-sandbox" in lines[0]
    for flag in ("-m", "-c"):
        assert flag not in lines[0]
        assert flag not in lines[1]


def test_codex_catalog_served_through_delegate_models(
    harness: loop.Harness, tmp_path: Path
) -> None:
    catalog = delegate_models("codex")
    assert catalog["source"] == "cli-catalog"
    assert catalog["fast_supported"] is True
    models = {entry["model"]: entry for entry in catalog["providers"][0]["models"]}
    assert models["gpt-6.1-sol"]["reasoning"] == ["low", "medium", "high"]
    assert models["gpt-6.1-sol"]["default_reasoning"] == "medium"
    assert models["gpt-6.1-sol"]["fast"] is True


def test_submit_selection_persistence_idempotency_and_zcode_rule(
    snow_config: Path, tmp_path: Path
) -> None:
    repo = loop.make_repo(tmp_path / "repo")
    store = TaskStore()
    store.init()
    selection = ModelSelection(provider="zai", model="glm-5.3", reasoning="high")
    task = delegation.submit_task(
        cwd=str(repo),
        agent="codex",
        input_text="plan",
        idempotency_key="unit-sel",
        selection=selection,
        store=store,
    )
    assert task["model_selection_request"] == {
        "provider": "zai",
        "model": "glm-5.3",
        "reasoning": "high",
    }
    persisted = TaskStore().task_dir(task["task_id"]) / "model-selection.json"
    assert selection.to_json() == __import__("json").loads(persisted.read_text())
    # same key + same selection replays the same task
    replay = delegation.submit_task(
        cwd=str(repo),
        agent="codex",
        input_text="plan",
        idempotency_key="unit-sel",
        selection=selection,
        store=store,
    )
    assert replay["task_id"] == task["task_id"]
    # same key + different selection is a conflicting request
    with pytest.raises(SnowError) as err:
        delegation.submit_task(
            cwd=str(repo),
            agent="codex",
            input_text="plan",
            idempotency_key="unit-sel",
            selection=ModelSelection(provider="zai", model="glm-5.3", reasoning="low"),
            store=store,
        )
    assert err.value.code == "idempotency_conflict"
    accepted = delegation.submit_task(
        cwd=str(repo),
        agent="zcode",
        input_text="plan",
        idempotency_key="unit-zcode",
        selection=ModelSelection(model="GLM-5.4"),
        store=store,
    )
    assert accepted["model_selection_request"] == {"model": "GLM-5.4"}
    with pytest.raises(SnowError) as err:
        delegation.submit_task(
            cwd=str(repo),
            agent="zcode",
            input_text="plan",
            idempotency_key="unit-zcode-tier",
            selection=ModelSelection(model="GLM-5.4", fast=True),
            store=store,
        )
    assert err.value.code == "model_option_unsupported"
    # a legacy replay without a selection still matches the stored fingerprint
    legacy = delegation.submit_task(
        cwd=str(repo),
        agent="codex",
        input_text="plan",
        idempotency_key="unit-legacy",
        store=store,
    )
    again = delegation.submit_task(
        cwd=str(repo), agent="codex", input_text="plan",
        idempotency_key="unit-legacy", store=store,
    )
    assert again["task_id"] == legacy["task_id"]


class OpenCodeSelectionHarness(JsonlAgentHarness):
    """Same fake contract as the opencode loop harness; only fixtures differ.

    The env-var names must match the shim template's hardcoded constants, so
    the dump/prompt channels are shared with test_delegation_loop_opencode.
    """

    AGENT = "opencode"
    CONFIG_ENV = "SNOW_FAKE_OPENCODE_CONFIG"
    CONFIG_NAME = "fake-opencode-selection-config.json"
    ARGV_DUMP_ENV = "SNOW_FAKE_OPENCODE_ARGV_DUMP"
    PROMPT_DUMP_ENV = "SNOW_FAKE_OPENCODE_DUMP_PROMPTS"


@pytest.fixture
def oc_harness(
    tmp_path: Path, fake_opencode_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> OpenCodeSelectionHarness:
    config_dir = loop.make_short_config_dir("snow-sel-oc-")
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_dir))
    loop.inject_fast_test_timings(monkeypatch)
    workdir = tmp_path / "delegation-oc"
    workdir.mkdir()
    instance = OpenCodeSelectionHarness(config_dir, workdir)
    instance.config.setdefault("probe", {})["catalog"] = [
        {
            "composite": "zai/glm-5.3",
            "id": "glm-5.3",
            "providerID": "zai",
            "name": "GLM 5.3",
            "variants": {"low": {"reasoningEffort": "low"}, "high": {"reasoningEffort": "high"}},
        },
        {
            "composite": "opencode-go/glm-5.3-flash",
            "id": "glm-5.3-flash",
            "providerID": "opencode-go",
            "name": "GLM 5.3 Flash",
            "variants": {},
        },
    ]
    instance.config["probe"]["default_model"] = "zai/glm-5.3"
    instance._write_config()
    instance.start_daemon()
    yield instance
    instance.stop_daemon()
    shutil.rmtree(config_dir, ignore_errors=True)


def _models_by_id(catalog: dict) -> dict[str, dict]:
    return {
        entry["model"]: entry
        for group in catalog["providers"]
        for entry in group["models"]
    }


def test_opencode_selection_applied_on_start_and_resume_rounds(
    oc_harness: OpenCodeSelectionHarness, tmp_path: Path
) -> None:
    repo = loop.make_repo(tmp_path / "repo")
    oc_harness.add_project(repo)
    submitted = oc_harness.submit(repo, provider="zai", model="glm-5.3", reasoning="high")
    assert submitted["model_selection_request"] == {
        "provider": "zai",
        "model": "glm-5.3",
        "reasoning": "high",
    }
    oc_harness.wait_for(submitted["task_id"], "completed")
    session = matrix.fake_session_id(oc_harness.store(), submitted["task_id"])
    lines = matrix.argv_lines(oc_harness)
    assert len(lines) == 2
    # 2.x takes the reasoning strength as a #variant suffix on the model id
    assert lines[0] == [
        "run", "-m", "zai/glm-5.3#high", "--format", "json", "--auto",
    ]
    assert lines[1] == [
        "run", "-s", session, "-m", "zai/glm-5.3#high", "--format", "json", "--auto",
    ]


def test_opencode_free_task_uses_next_provider_after_exit(oc_harness, tmp_path):
    repo = loop.make_repo(tmp_path / "repo")
    oc_harness.add_project(repo, implement_steps=["fail_exit", "noop"])
    (oc_harness.config_dir / "config.yaml").write_text(
        "task_config:\n  opencode:\n"
        "    - {model: zai/glm-5.3, effort: low}\n"
        "    - {provider: opencode-go, model: glm-5.3-flash}\n"
    )
    task = oc_harness.submit(repo, workflow="free")
    final = oc_harness.wait_for(task["task_id"], "completed")
    assert final["model_selection_request"] == {
        "provider": "opencode-go", "model": "glm-5.3-flash",
    }
    lines = matrix.argv_lines(oc_harness)
    assert [line[line.index("-m") + 1] for line in lines] == [
        "zai/glm-5.3#low", "opencode-go/glm-5.3-flash",
    ]


def test_opencode_catalog_served_through_delegate_models(
    oc_harness: OpenCodeSelectionHarness,
) -> None:
    """2.x: ids from ``models``, variants and the default from ``api``."""
    catalog = delegate_models("opencode")
    assert catalog["source"] == "cli-catalog"
    assert catalog["source_command"] == "opencode models + opencode api model.list"
    assert catalog["default"] == {"provider": "zai", "model": "glm-5.3"}
    models = _models_by_id(catalog)
    assert models["glm-5.3"]["reasoning"] == ["high", "low"]
    assert models["glm-5.3-flash"]["reasoning"] == []
    # the native model list carries provider credentials; none reach the catalog
    assert "fake-secret-api-key" not in str(catalog)


def test_opencode_legacy_cli_keeps_the_variant_flag(
    oc_harness: OpenCodeSelectionHarness, tmp_path: Path
) -> None:
    """A 1.x CLI still lists ``--variant``; its verbose listing feeds the catalog."""
    oc_harness.config["probe"]["cli"] = "legacy"
    oc_harness._write_config()
    catalog = delegate_models("opencode")
    assert catalog["source_command"] == "opencode models --verbose"
    assert catalog["default"] == {"provider": "zai", "model": "glm-5.3"}
    assert _models_by_id(catalog)["glm-5.3"]["reasoning"] == ["high", "low"]

    repo = loop.make_repo(tmp_path / "repo")
    oc_harness.add_project(repo)
    submitted = oc_harness.submit(repo, provider="zai", model="glm-5.3", reasoning="high")
    oc_harness.wait_for(submitted["task_id"], "completed")
    session = matrix.fake_session_id(oc_harness.store(), submitted["task_id"])
    lines = matrix.argv_lines(oc_harness)
    assert len(lines) == 2
    assert lines[0] == [
        "run", "-m", "zai/glm-5.3", "--variant", "high", "--format", "json", "--auto",
    ]
    assert lines[1] == [
        "run", "-s", session, "-m", "zai/glm-5.3", "--variant", "high",
        "--format", "json", "--auto",
    ]


def test_opencode_unknown_variant_rejected_before_spawn(
    oc_harness: OpenCodeSelectionHarness, tmp_path: Path
) -> None:
    repo = loop.make_repo(tmp_path / "repo")
    oc_harness.add_project(repo)
    submitted = oc_harness.submit(repo, provider="zai", model="glm-5.3", reasoning="max")
    oc_harness.wait_for(submitted["task_id"], "failed")
    shown = oc_harness.show(submitted["task_id"])
    assert shown["error"]["code"] == "agent_model_invalid"
    assert matrix.argv_lines(oc_harness) == []
