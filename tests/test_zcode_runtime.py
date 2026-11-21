"""Run the account bridge against native-library and HTTP boundary doubles."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

HELPER = Path(__file__).resolve().parents[1] / "src/snow_agent/adapters/zcode_runtime.mjs"


@pytest.fixture
def account_runtime(tmp_path: Path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for the ZCode account runtime")
    home = tmp_path / "home"
    state = home / ".zcode/v2"
    state.mkdir(parents=True)
    settings = {
        "providerFamilyDomain": "bigmodel",
        "locale": "zh-CN",
        "providerFamilyConnectionSelections": {"bigmodel": {"kind": "individual-coding-plan"}},
    }
    (state / "setting.json").write_text(json.dumps(settings))
    (state / "telemetry-state.json").write_text(json.dumps({"deviceMid": "test-device"}))
    personal = {
        "config": {
            "defaultModelSelection": {
                "providerId": "account:bigmodel-individual-coding-plan",
                "modelId": "GLM-5.3-Flash",
                "options": {"reasoningLevel": "high"},
            }
        }
    }
    (state / "provider_config.json").write_text(json.dumps(personal))
    resources = tmp_path / "Resources"
    for name in ["main", "host"]:
        (resources / "app.asar/out" / name).mkdir(parents=True)
    (resources / "app.asar/package.json").write_text('{"type":"module"}')
    (resources / "app.asar/out/main/chunk-store.js").write_text("""
// "createCredentialService"
import fs from 'node:fs/promises';
globalThis.fetch = async (url, init) => {
  if (init.headers['X-Device-Mid'] !== 'test-device') throw Error('missing source header');
  return {ok:true, json:async()=>JSON.parse(await fs.readFile(process.env.TEST_BILLING))};
};
export function createCredentialService() {
  const data={'oauth:active_provider':'bigmodel',
    'oauth:bigmodel:user_info':'{"id":"test-user"}',
    'oauth:bigmodel:access_token':'OAUTH-SECRET', 'zcodejwttoken':'JWT-SECRET'};
  return {load:async key=>data[key]};
}
""")
    (resources / "app.asar/out/host/chunk-account.js").write_text("""
// "ProjectAccessTokenClient" "buildZCodeSourceHeadersFromContext"
export class ProjectAccessTokenClient {
  async resolve() {return {token:process.env.TEST_MISSING_KEY?'':'REQUEST-SECRET'};}
}
export function buildZCodeSourceHeadersFromContext(context) {
  return {'X-Device-Mid':context.deviceMid};
}
""")
    (resources / "config/provider").mkdir(parents=True)
    (resources / "config/provider/zcode-builtin.json").write_text(
        json.dumps(
            {
                "config": {
                    "providerConfigRules": {
                        "providerRules": [
                            {
                                "providerId": "account:bigmodel-start-plan",
                                "config": {
                                    "api": {
                                        "type": "anthropic-messages",
                                        "baseUrl": "https://zcode.z.ai/start",
                                    }
                                },
                            },
                            {
                                "providerId": "account:bigmodel-individual-coding-plan",
                                "config": {
                                    "api": {
                                        "type": "anthropic-messages",
                                        "baseUrl": "https://open.bigmodel.cn/api/anthropic",
                                    }
                                },
                            },
                        ],
                        "templateRules": [
                            {
                                "templateId": "bigmodel-api",
                                "config": {"builtinModelIds": ["GLM-5.3-Flash", "GLM-5.3"]},
                            }
                        ],
                    }
                }
            }
        )
    )
    work = tmp_path / "task"
    work.mkdir()
    billing = tmp_path / "billing.json"
    billing.write_text('{"code":0,"data":{"plans":[],"balances":[]}}')

    def run(envelope=None, **env):
        if envelope is not None:
            billing.write_text(json.dumps(envelope))
        result = subprocess.run(
            [
                node,
                str(HELPER),
                str(resources),
                str(work),
                str(work / "zcode-model.json"),
                "3.18.2",
            ],
            env={
                **os.environ,
                "HOME": str(home),
                "ZCODE_DATA_BASE_DIR": str(home),
                "TEST_BILLING": str(billing),
                **env,
            },
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert all(
            secret not in result.stdout + result.stderr
            for secret in ["JWT-SECRET", "OAUTH-SECRET", "REQUEST-SECRET"]
        )
        data = json.loads(result.stdout) if result.returncode == 0 else None
        return result, data, work

    return run


def free_plan(**plan_changes):
    return {
        "code": 0,
        "data": {
            "server_time": 1000,
            "plans": [
                {
                    "user_plan_id": "free",
                    "status": "active",
                    "plan_id": "start-plan",
                    "ends_at": 2000,
                    **plan_changes,
                }
            ],
            "balances": [{"user_plan_id": "free", "capabilities": ["model:GLM-5.3-Flash"]}],
        },
    }


def test_available_start_plan_precedes_coding_plan(account_runtime):
    result, data, work = account_runtime(free_plan())
    assert result.returncode == 0
    assert data["selection"]["plan"] == "start-plan"
    assert data["selection"]["start_status"] == "available"
    assert data["app_version"] == "3.18.2"
    private = Path(data["personal"])
    assert private.stat().st_mode & 0o777 == 0o600
    config = json.loads(private.read_text())["config"]
    assert len(config["providerConfigRules"]["providerRules"]) == 1
    provider = config["providerConfigRules"]["providerRules"][0]
    # The account JWT rides as the Authorization header (the CLI never
    # overrides an existing one); access.apiKey carries the project-access
    # token that satisfies the client-signing credential parser.
    assert provider["config"]["access"]["apiKey"] == "REQUEST-SECRET"
    assert provider["config"]["api"]["headers"]["Authorization"] == "Bearer JWT-SECRET"
    assert provider["config"]["api"]["baseUrl"] == "https://zcode.z.ai/start"
    assert "MiniMax" not in private.read_text() and "openai" not in private.read_text()
    assert all("SECRET" not in p.read_text() for p in [work / "zcode-model.json"])
    rules = config["modelConfigRules"]["providerModelRules"]
    assert {r["modelId"] for r in rules if r["config"]["enabled"]} == {"GLM-5.3-Flash"}


@pytest.mark.parametrize(
    "capabilities,show_name",
    [
        # The real balance endpoint reports lowercase capability ids while the
        # native catalog ids are mixed-case.
        (["model:glm-5.3-flash"], "GLM-5.3-Flash"),
        ([], "GLM-5.3-Flash"),
    ],
)
def test_start_plan_capability_normalizes_onto_catalog_model(
    account_runtime, capabilities, show_name
):
    envelope = free_plan()
    envelope["data"]["balances"] = [
        {"user_plan_id": "free", "capabilities": capabilities, "show_name": show_name}
    ]
    result, data, _ = account_runtime(envelope)
    assert result.returncode == 0
    assert data["selection"]["plan"] == "start-plan"
    assert data["selection"]["model"] == "GLM-5.3-Flash"


@pytest.mark.parametrize(
    "envelope,status",
    [
        (free_plan(status="expired"), "unavailable"),
        (free_plan(ends_at=900), "unavailable"),
        ({"code": 0, "data": {"plans": [], "balances": []}}, "unavailable"),
        ({"code": 3001}, "query_failed"),
    ],
)
def test_unusable_start_plan_uses_connected_coding_plan(account_runtime, envelope, status):
    result, data, _ = account_runtime(envelope)
    assert result.returncode == 0
    assert data["selection"]["plan"] == "individual-coding-plan"
    assert data["selection"]["start_status"] == status
    config = json.loads(Path(data["personal"]).read_text())["config"]
    assert config["providerConfigRules"]["providerRules"][0]["config"]["access"]["apiKey"] == (
        "REQUEST-SECRET"
    )


def test_resume_keeps_task_selection_when_free_plan_becomes_available(account_runtime):
    _, first, _ = account_runtime()
    _, resumed, _ = account_runtime(free_plan())
    assert first["selection"] == resumed["selection"]


def test_pinned_start_plan_without_signing_credential_fails(account_runtime):
    """A pinned task never silently switches when the signing token is gone."""
    _, _, work = account_runtime(free_plan())
    # Remove the previous round's private file as the Python process owner does.
    for directory in work.glob("zcode-runtime-*"):
        shutil.rmtree(directory)
    result, data, _ = account_runtime(free_plan(), TEST_MISSING_KEY="1")
    assert result.returncode != 0
    assert data is None
    assert not list(work.glob("zcode-runtime-*"))


def test_expired_pinned_start_plan_fails_without_silent_switch(account_runtime):
    _, _, work = account_runtime(free_plan())
    # Remove the previous round's private file as the Python process owner does.
    for directory in work.glob("zcode-runtime-*"):
        shutil.rmtree(directory)
    result, data, _ = account_runtime(free_plan(status="expired"))
    assert result.returncode != 0
    assert data is None
    assert not list(work.glob("zcode-runtime-*"))


def test_missing_coding_credentials_fail_without_personal_provider_fallback(account_runtime):
    result, data, work = account_runtime(TEST_MISSING_KEY="1")
    assert result.returncode != 0
    assert data is None
    assert not list(work.glob("zcode-runtime-*"))
    assert not (work / "zcode-model.json").exists()
