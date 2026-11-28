"""Run the account bridge against native-library and HTTP boundary doubles."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from snow_agent.core.model_catalog import parse_zcode_catalog

HELPER = Path(__file__).resolve().parents[1] / "src/snow_agent/adapters/zcode_runtime.mjs"

BUILTIN_FIXTURE = {
    "config": {
        "providerConfigRules": {
            "providerRules": [
                {
                    "providerId": "account:bigmodel-start-plan",
                    "config": {
                        "builtinModelIds": ["GLM-5.3-Flash", "GLM-5.2", "GLM-5-Turbo"],
                        "api": {
                            "type": "anthropic-messages",
                            "baseUrl": "https://zcode.z.ai/start",
                        },
                    },
                },
                {
                    "providerId": "account:bigmodel-individual-coding-plan",
                    "config": {
                        "builtinModelIds": ["GLM-5.3", "GLM-5.3-Flash"],
                        "api": {
                            "type": "anthropic-messages",
                            "baseUrl": "https://open.bigmodel.cn/api/anthropic",
                        },
                    },
                },
                {
                    "providerId": "account:bigmodel-team-coding-plan",
                    "config": {
                        "builtinModelIds": ["GLM-5.3", "GLM-5.3-Flash"],
                        "api": {
                            "type": "anthropic-messages",
                            "baseUrl": "https://open.bigmodel.cn/api/team/anthropic",
                        },
                    },
                },
                {
                    "providerId": "account:zai-start-plan",
                    "config": {
                        "builtinModelIds": ["GLM-5.3-Flash", "GLM-5.2", "GLM-5-Turbo"],
                        "api": {
                            "type": "anthropic-messages",
                            "baseUrl": "https://zcode.z.ai/start",
                        },
                    },
                },
                {
                    "providerId": "account:zai-individual-coding-plan",
                    "config": {
                        "builtinModelIds": ["GLM-5.3", "GLM-5.3-Flash"],
                        "api": {
                            "type": "anthropic-messages",
                            "baseUrl": "https://api.z.ai/api/anthropic",
                        },
                    },
                },
                {
                    "providerId": "account:zai-team-coding-plan",
                    "config": {
                        "builtinModelIds": ["GLM-5.3", "GLM-5.3-Flash"],
                        "api": {
                            "type": "anthropic-messages",
                            "baseUrl": "https://api.z.ai/api/team/anthropic",
                        },
                    },
                },
            ],
            "templateRules": [
                {
                    "templateId": "bigmodel-api",
                    "config": {"builtinModelIds": ["GLM-5.3", "GLM-5.3-Flash"]},
                },
                {
                    "templateId": "zai-api",
                    "config": {"builtinModelIds": ["GLM-5.3", "GLM-5.3-Flash"]},
                },
            ],
        }
    }
}

SECRETS = [
    "JWT-SECRET",
    "OAUTH-SECRET",
    "LINKED-OAUTH-SECRET",
    "REFRESHED-OAUTH-SECRET",
    "EXPIRED-OAUTH-SECRET",
    "REQUEST-SECRET",
    "ORG-SECRET-ID",
    "PROJ-SECRET-ID",
    "test-device-secret-mid",
]


@pytest.fixture
def account_runtime(tmp_path: Path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for the ZCode account runtime")
    home = tmp_path / "home"
    state = home / ".zcode/v2"
    state.mkdir(parents=True)
    settings_path = state / "setting.json"
    personal_path = state / "provider_config.json"
    telemetry_path = state / "telemetry-state.json"
    token_calls_path = tmp_path / "token-calls.jsonl"

    def configure(
        *,
        family: str = "bigmodel",
        connection: dict | None = None,
        has_connection: bool = True,
        desktop_default: dict | None = None,
        telemetry: bool = True,
        endpoint: str | None = None,
    ):
        selections = {}
        if has_connection:
            selections[family] = (
                connection
                if connection is not None
                else {"kind": "individual-coding-plan"}
            )
        settings = {
            "providerFamilyDomain": family,
            "locale": "zh-CN",
            "providerFamilyConnectionSelections": selections,
        }
        if endpoint:
            settings["zcodeEndpointOrigin"] = endpoint
        settings_path.write_text(json.dumps(settings))
        if telemetry:
            telemetry_path.write_text(json.dumps({"deviceMid": "test-device-secret-mid"}))
        elif telemetry_path.exists():
            telemetry_path.unlink()
        default_sel = (
            desktop_default
            if desktop_default is not None
            else {
                "providerId": f"account:{family}-individual-coding-plan",
                "modelId": "GLM-5.3-Flash",
                "options": {"reasoningLevel": "high"},
            }
        )
        personal_path.write_text(json.dumps({"config": {"defaultModelSelection": default_sel}}))

    configure()

    resources = tmp_path / "Resources"
    for name in ["main", "host"]:
        (resources / "app.asar/out" / name).mkdir(parents=True)
    (resources / "app.asar/package.json").write_text('{"type":"module"}')
    (resources / "app.asar/out/main/chunk-store.js").write_text("""
// "createCredentialService"
import fs from 'node:fs/promises';
globalThis.fetch = async (url, init) => {
  if (init.headers['X-Device-Mid'] !== 'test-device-secret-mid') {
    throw Error('missing source header');
  }
  if (String(url).includes('/api/v1/oauth/profile')) {
    if (process.env.TEST_PROFILE_CALLS) {
      await fs.appendFile(process.env.TEST_PROFILE_CALLS, String(url) + '\\n');
    }
    if (process.env.TEST_PROFILE_HTTP_ERROR) {
      return { ok: false, status: Number(process.env.TEST_PROFILE_HTTP_ERROR), json: async () => ({}) };
    }
    if (process.env.TEST_PROFILE_JSON) {
      return { ok: true, json: async () => JSON.parse(process.env.TEST_PROFILE_JSON) };
    }
  }
  if (process.env.TEST_HTTP_ERROR) {
    return { ok: false, status: Number(process.env.TEST_HTTP_ERROR), json: async () => ({}) };
  }
  return { ok: true, json: async () => JSON.parse(await fs.readFile(process.env.TEST_BILLING)) };
};
export function createCredentialService() {
  const active = process.env.TEST_LOGIN_PROVIDER === '__NONE__'
    ? null
    : (process.env.TEST_LOGIN_PROVIDER || 'bigmodel');
  const jwt = process.env.TEST_MISSING_JWT
    ? null
    : (process.env.TEST_JWT_VALUE || 'JWT-SECRET');
  const data = {
    'oauth:active_provider': active,
    'oauth:session_revision': process.env.TEST_SESSION_REVISION || null,
    'oauth:bigmodel:user_info': '{"id":"test-user"}',
    'oauth:bigmodel:access_token': process.env.TEST_DIRECT_ACCESS_TOKEN || 'OAUTH-SECRET',
    'oauth:zai:user_info': '{"id":"test-user"}',
    'oauth:zai:access_token': process.env.TEST_DIRECT_ACCESS_TOKEN || 'OAUTH-SECRET',
    'oauth:zai_cn:user_info': '{"user_id":"test-user","name":"CN User"}',
    'oauth:zai_cn:access_token': process.env.TEST_DIRECT_ACCESS_TOKEN || 'OAUTH-SECRET',
    'oauth:linked_bigmodel': process.env.TEST_LINKED_BIGMODEL || null,
    'zcodejwttoken': jwt,
  };
  return {
    load: async key => data[key] ?? null,
    updateMany: async (updates, opts) => {
      if (process.env.TEST_STORE_UPDATES) {
        await fs.appendFile(
          process.env.TEST_STORE_UPDATES,
          JSON.stringify({
            expected: opts?.expected || null,
            keys: Object.keys(updates).sort(),
            linkedParsed: updates['oauth:linked_bigmodel']
              ? JSON.parse(updates['oauth:linked_bigmodel'])
              : null,
          }) + '\\n',
        );
      }
      if (process.env.TEST_STORE_CONFLICT === '1') return false;
      for (const [k, v] of Object.entries(opts?.expected || {})) {
        if ((data[k] ?? null) !== v) return false;
      }
      for (const [k, v] of Object.entries(updates)) {
        data[k] = v;
      }
      return true;
    },
  };
}
""")
    (resources / "app.asar/out/host/chunk-account.js").write_text("""
// "ProjectAccessTokenClient" "buildZCodeSourceHeadersFromContext"
import fs from 'node:fs/promises';
export class ProjectAccessTokenClient {
  async resolve(opts) {
    if (process.env.TEST_TOKEN_CALLS) {
      await fs.appendFile(
        process.env.TEST_TOKEN_CALLS,
        JSON.stringify({
          family: opts.family,
          origin: opts.origin,
          team: opts.team || null,
          accountId: opts.accountId || null,
          tokenTag: opts.loginToken === 'LINKED-OAUTH-SECRET'
            ? 'linked'
            : opts.loginToken === 'REFRESHED-OAUTH-SECRET'
              ? 'refreshed'
              : opts.loginToken === 'EXPIRED-OAUTH-SECRET'
                ? 'expired'
                : 'direct',
        }) + '\\n'
      );
    }
    if (process.env.TEST_REJECT_LOGIN_TOKENS) {
      const rejected = process.env.TEST_REJECT_LOGIN_TOKENS.split(',');
      if (rejected.includes(opts.loginToken)) {
        throw new Error('project_token_invalid_response');
      }
    }
    const out = { token: process.env.TEST_MISSING_KEY ? '' : (process.env.TEST_REQUEST_TOKEN || 'REQUEST-SECRET') };
    if (process.env.TEST_TOKEN_EXPIRES_AT) {
      out.expiresAt = Number(process.env.TEST_TOKEN_EXPIRES_AT);
    }
    return out;
  }
}
export function buildZCodeSourceHeadersFromContext(context) {
  return { 'X-Device-Mid': context.deviceMid };
}
""")
    (resources / "config/provider").mkdir(parents=True)
    (resources / "config/provider/zcode-builtin.json").write_text(json.dumps(BUILTIN_FIXTURE))
    work = tmp_path / "task"
    work.mkdir()
    billing = tmp_path / "billing.json"
    billing.write_text('{"code":0,"data":{"plans":[],"balances":[]}}')

    def _base_env(extra: dict[str, str]) -> dict[str, str]:
        # Shells inside ZCode Desktop export the app's real bundled catalog
        # via ZCODE_BUILTIN_PROVIDER_CONFIG_FILE; strip it so the runtime
        # always reads the fixture catalog.
        inherited = {
            key: value
            for key, value in os.environ.items()
            if key != "ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"
        }
        return {
            **inherited,
            "HOME": str(home),
            "ZCODE_DATA_BASE_DIR": str(home),
            "TEST_BILLING": str(billing),
            "TEST_TOKEN_CALLS": str(token_calls_path),
            **extra,
        }

    def run(envelope=None, *, model=None, **env):
        if envelope is not None:
            billing.write_text(json.dumps(envelope))
        command = [
            node,
            str(HELPER),
            str(resources),
            str(work),
            str(work / "zcode-model.json"),
            "3.18.2",
        ]
        if model:
            command.append(model)
        result = subprocess.run(
            command,
            env=_base_env(env),
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert all(secret not in result.stdout + result.stderr for secret in SECRETS)
        data = json.loads(result.stdout) if result.returncode == 0 else None
        return result, data, work

    def catalog(envelope=None, **env):
        if envelope is not None:
            billing.write_text(json.dumps(envelope))
        result = subprocess.run(
            [node, str(HELPER), "--catalog", str(resources), "3.18.2"],
            env=_base_env(env),
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert all(secret not in result.stdout + result.stderr for secret in SECRETS)
        raw = json.loads(result.stdout) if result.returncode == 0 else None
        parsed = parse_zcode_catalog(raw) if raw is not None else None
        return result, raw, parsed

    run.configure = configure
    run.catalog = catalog
    run.work = work
    run.home = home
    run.resources = resources
    run.token_calls = token_calls_path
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
    assert provider["config"]["access"]["apiKey"] == "REQUEST-SECRET"
    assert provider["config"]["api"]["headers"]["Authorization"] == "Bearer JWT-SECRET"
    assert provider["config"]["api"]["baseUrl"] == "https://zcode.z.ai/start"
    assert "MiniMax" not in private.read_text() and "openai" not in private.read_text()
    assert all("SECRET" not in p.read_text() for p in [work / "zcode-model.json"])
    rules = config["modelConfigRules"]["providerModelRules"]
    assert {r["modelId"] for r in rules if r["config"]["enabled"]} == {"GLM-5.3-Flash"}


def test_start_plan_capability_normalizes_onto_catalog_model(account_runtime):
    capabilities, show_name = ["model:glm-5.3-flash"], "GLM-5.3-Flash"
    envelope = free_plan()
    envelope["data"]["balances"] = [
        {"user_plan_id": "free", "capabilities": capabilities, "show_name": show_name}
    ]
    cat_res, _, catalog = account_runtime.catalog(envelope)
    assert cat_res.returncode == 0
    start_group = catalog["providers"][0]
    assert start_group["availability"] == "available"
    assert [m["model"] for m in start_group["models"]] == ["GLM-5.3-Flash"]
    assert catalog["default"]["plan"] == "start-plan"
    assert catalog["default"]["model"] == "GLM-5.3-Flash"
    assert catalog["default"]["status"] == "confirmed"
    # Catalog query must be strictly read-only: no task files or token refreshes.
    assert not list(account_runtime.work.glob("zcode-runtime-*"))
    assert not (account_runtime.work / "zcode-model.json").exists()
    assert not account_runtime.token_calls.exists()

    result, data, _ = account_runtime(envelope)
    assert result.returncode == 0
    assert data["selection"]["plan"] == "start-plan"
    assert data["selection"]["model"] == "GLM-5.3-Flash"


def test_start_plan_other_promo_model_matches_catalog_and_task_startup(account_runtime):
    """Unranked live grants stay visible and do not become the launch model."""
    envelope = free_plan()
    envelope["data"]["balances"] = [
        {"user_plan_id": "free", "capabilities": ["model:glm-5.2", "model:glm-5-turbo"]}
    ]
    cat_res, _, catalog = account_runtime.catalog(envelope)
    assert cat_res.returncode == 0
    start_group = catalog["providers"][0]
    assert [m["model"] for m in start_group["models"]] == ["GLM-5.2", "GLM-5-Turbo"]
    assert {entry["policy"] for entry in start_group["models"]} == {"deny"}
    assert catalog["default"]["plan"] == "individual-coding-plan"
    assert catalog["default"]["model"] == "GLM-5.3-Flash"
    assert catalog["default"]["status"] == "confirmed"

    result, data, _ = account_runtime(envelope)
    assert result.returncode == 0
    assert data["selection"]["plan"] == "individual-coding-plan"
    assert data["selection"]["model"] == "GLM-5.3-Flash"
    config = json.loads(Path(data["personal"]).read_text())["config"]
    provider = config["providerConfigRules"]["providerRules"][0]
    assert provider["providerId"] == "snow-bigmodel-individual-coding-plan"
    assert "GLM-5.2" not in json.dumps(config)
    rules = config["modelConfigRules"]["providerModelRules"]
    assert {r["modelId"] for r in rules if r["config"]["enabled"]} == {"GLM-5.3-Flash"}


@pytest.mark.parametrize(
    "family,conn,expected_plan,expected_label",
    [
        ("bigmodel", {"kind": "individual-coding-plan"}, "individual-coding-plan", "Coding Plan (Individual)"),
        (
            "bigmodel",
            {
                "kind": "team-coding-plan",
                "organizationId": "ORG-SECRET-ID",
                "projectId": "PROJ-SECRET-ID",
            },
            "team-coding-plan",
            "Coding Plan (Team)",
        ),
        ("zai", {"kind": "individual-coding-plan"}, "individual-coding-plan", "Coding Plan (Individual)"),
        (
            "zai",
            {
                "kind": "team-coding-plan",
                "organizationId": "ORG-SECRET-ID",
                "projectId": "PROJ-SECRET-ID",
            },
            "team-coding-plan",
            "Coding Plan (Team)",
        ),
    ],
)
def test_both_families_and_individual_team_coding_plan_catalog_and_fallback(
    account_runtime, family, conn, expected_plan, expected_label
):
    account_runtime.configure(family=family, connection=conn)
    empty_start = {"code": 0, "data": {"plans": [], "balances": []}}
    cat_res, _, catalog = account_runtime.catalog(empty_start, TEST_LOGIN_PROVIDER=family)
    assert cat_res.returncode == 0
    assert catalog["account"]["family"] == family
    start_group, coding_group = catalog["providers"]
    assert start_group["provider"] == f"account:{family}-start-plan"
    assert start_group["availability"] == "no_entitlement"
    assert coding_group["provider"] == f"account:{family}-{expected_plan}"
    assert coding_group["label"] == expected_label
    assert coding_group["availability"] == "connected"
    assert [m["model"] for m in coding_group["models"]] == ["GLM-5.3", "GLM-5.3-Flash"]
    assert catalog["default"]["plan"] == expected_plan
    assert catalog["default"]["provider"] == f"account:{family}-{expected_plan}"
    expected_model = "GLM-5.3-Flash"
    assert catalog["default"]["model"] == expected_model
    assert catalog["default"]["status"] == "confirmed"

    result, data, _ = account_runtime(empty_start, TEST_LOGIN_PROVIDER=family)
    assert result.returncode == 0
    assert data["selection"]["family"] == family
    assert data["selection"]["plan"] == expected_plan
    assert data["selection"]["source_provider"] == f"account:{family}-{expected_plan}"
    assert data["selection"]["model"] == expected_model
    if expected_plan == "team-coding-plan":
        calls = [json.loads(line) for line in account_runtime.token_calls.read_text().splitlines()]
        assert calls[-1]["team"] == {
            "organizationId": "ORG-SECRET-ID",
            "projectId": "PROJ-SECRET-ID",
        }


@pytest.mark.parametrize(
    "envelope,task_status,catalog_status",
    [
        (free_plan(status="expired"), "unavailable", "expired"),
        (free_plan(ends_at=900), "unavailable", "expired"),
        ({"code": 0, "data": {"plans": [], "balances": []}}, "unavailable", "no_entitlement"),
        (
            {
                "code": 0,
                "data": {
                    "server_time": 1000,
                    "plans": [{"user_plan_id": "free", "status": "active", "plan_id": "start-plan", "ends_at": 2000}],
                    "balances": [],
                },
            },
            "unavailable",
            "no_entitlement",
        ),
        ({"code": 3001}, "query_failed", "query_failed"),
    ],
)
def test_unusable_start_plan_uses_connected_coding_plan(
    account_runtime, envelope, task_status, catalog_status
):
    cat_res, _, catalog = account_runtime.catalog(envelope)
    assert cat_res.returncode == 0
    start_group, coding_group = catalog["providers"]
    assert start_group["availability"] == catalog_status
    assert start_group["models"] == []
    assert [m["model"] for m in coding_group["models"]] == ["GLM-5.3", "GLM-5.3-Flash"]
    assert catalog["default"]["status"] == "confirmed"
    assert catalog["default"]["plan"] == "individual-coding-plan"

    result, data, _ = account_runtime(envelope)
    assert result.returncode == 0
    assert data["selection"]["plan"] == "individual-coding-plan"
    assert data["selection"]["start_status"] == task_status
    config = json.loads(Path(data["personal"]).read_text())["config"]
    assert config["providerConfigRules"]["providerRules"][0]["config"]["access"]["apiKey"] == (
        "REQUEST-SECRET"
    )


def test_catalog_handles_http_error_and_login_failures_while_keeping_known_catalog(
    account_runtime,
):
    # Balance HTTP 500 -> query_failed, Coding Plan known models still returned.
    res_http, _, cat_http = account_runtime.catalog(free_plan(), TEST_HTTP_ERROR="500")
    assert res_http.returncode == 0
    assert cat_http["source"] == "builtin-catalog"
    assert cat_http["providers"][0]["availability"] == "query_failed"
    assert cat_http["providers"][0]["known_models"] == ["GLM-5.3-Flash", "GLM-5.2", "GLM-5-Turbo"]
    assert cat_http["providers"][0]["models"] == []
    assert [m["model"] for m in cat_http["providers"][1]["models"]] == ["GLM-5.3", "GLM-5.3-Flash"]
    assert cat_http["default"]["status"] == "confirmed"
    assert cat_http["default"]["plan"] == "individual-coding-plan"

    # Not logged in -> account_unavailable, known catalog still returned, desktop default not confirmed.
    account_runtime.configure(
        desktop_default={
            "providerId": "account:bigmodel-individual-coding-plan",
            "modelId": "GLM-5.3",
            "options": {"reasoningLevel": "high"},
        }
    )
    res_login, _, cat_login = account_runtime.catalog(free_plan(), TEST_LOGIN_PROVIDER="__NONE__")
    assert res_login.returncode == 0
    assert cat_login["account"]["status"] == "not_logged_in"
    assert cat_login["providers"][0]["availability"] == "account_unavailable"
    assert cat_login["providers"][1]["availability"] == "account_unavailable"
    assert [m["model"] for m in cat_login["providers"][1]["models"]] == ["GLM-5.3", "GLM-5.3-Flash"]
    assert cat_login["default"]["status"] == "unknown"
    assert cat_login["default"]["model"] is None

    # Missing JWT -> account_unavailable on Start Plan.
    res_jwt, _, cat_jwt = account_runtime.catalog(free_plan(), TEST_MISSING_JWT="1")
    assert res_jwt.returncode == 0
    assert cat_jwt["providers"][0]["availability"] == "account_unavailable"
    assert cat_jwt["default"]["status"] == "confirmed"
    assert cat_jwt["default"]["plan"] == "individual-coding-plan"


def test_neither_plan_available_fails_with_recoverable_error(account_runtime):
    account_runtime.configure(has_connection=False)
    empty_start = {"code": 0, "data": {"plans": [], "balances": []}}
    cat_res, _, catalog = account_runtime.catalog(empty_start)
    assert cat_res.returncode == 0
    assert catalog["providers"][1]["availability"] == "connection_missing"
    assert catalog["providers"][1]["models"] == []
    assert catalog["providers"][1]["known_models"] == ["GLM-5.3", "GLM-5.3-Flash"]
    assert catalog["default"]["status"] == "unavailable"
    assert catalog["default"]["model"] is None

    result, data, work = account_runtime(empty_start)
    assert result.returncode != 0
    assert data is None
    err_payload = json.loads(result.stderr.strip().splitlines()[-1])
    assert err_payload["error_code"] == "no_usable_plan"
    assert not list(work.glob("zcode-runtime-*"))
    assert not (work / "zcode-model.json").exists()


def test_resume_keeps_task_selection_when_free_plan_becomes_available(account_runtime):
    _, first, _ = account_runtime()
    _, resumed, _ = account_runtime(free_plan())
    assert first["selection"] == resumed["selection"]


def test_pinned_start_plan_without_signing_credential_fails(account_runtime):
    """A pinned task never silently switches when the signing token is gone."""
    _, _, work = account_runtime(free_plan())
    for directory in work.glob("zcode-runtime-*"):
        shutil.rmtree(directory)
    result, data, _ = account_runtime(free_plan(), TEST_MISSING_KEY="1")
    assert result.returncode != 0
    assert data is None
    assert not list(work.glob("zcode-runtime-*"))


def test_expired_pinned_start_plan_fails_without_silent_switch(account_runtime):
    _, _, work = account_runtime(free_plan())
    for directory in work.glob("zcode-runtime-*"):
        shutil.rmtree(directory)
    result, data, _ = account_runtime(free_plan(status="expired"))
    assert result.returncode != 0
    assert data is None
    err_payload = json.loads(result.stderr.strip().splitlines()[-1])
    assert err_payload["error_code"] == "pinned_start_plan_unavailable"
    assert not list(work.glob("zcode-runtime-*"))


def test_missing_coding_credentials_fail_without_personal_provider_fallback(account_runtime):
    result, data, work = account_runtime(TEST_MISSING_KEY="1")
    assert result.returncode != 0
    assert data is None
    assert not list(work.glob("zcode-runtime-*"))
    assert not (work / "zcode-model.json").exists()


def _make_fake_jwt(payload: dict) -> str:
    import base64

    def b64u(obj: dict) -> str:
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    return f"{b64u({'alg': 'HS256', 'typ': 'JWT'})}.{b64u(payload)}.FAKE-JWT-SIGNATURE"


def test_credential_expires_at_decoded_from_jwt_without_leaking_secrets(account_runtime):
    """JWT exp is emitted as UTC ISO-8601; token/jti/signature never leak to stdout or model file."""
    project_jwt = _make_fake_jwt(
        {"exp": 1800000000, "jti": "PROJECT-JTI-SECRET", "token_use": "project_access"}
    )
    result, data, work = account_runtime(TEST_REQUEST_TOKEN=project_jwt)
    assert result.returncode == 0
    assert data["credential_expires_at"] == "2027-01-15T08:00:00+00:00"
    for leaked in (project_jwt, "PROJECT-JTI-SECRET", "FAKE-JWT-SIGNATURE"):
        assert leaked not in result.stdout + result.stderr
        assert leaked not in (work / "zcode-model.json").read_text()


def test_start_plan_picks_earliest_expiry_across_signing_and_account_jwt(account_runtime):
    """When Start Plan carries both account JWT and signing token, the earlier expiry wins."""
    signing_jwt = _make_fake_jwt({"exp": 1800000000, "jti": "SIGN-JTI"})
    account_jwt = _make_fake_jwt({"exp": 1800003600, "jti": "ACCT-JTI"})
    result, data, _ = account_runtime(
        free_plan(), TEST_REQUEST_TOKEN=signing_jwt, TEST_JWT_VALUE=account_jwt
    )
    assert result.returncode == 0
    assert data["selection"]["plan"] == "start-plan"
    assert data["credential_expires_at"] == "2027-01-15T08:00:00+00:00"
    assert "SIGN-JTI" not in result.stdout and "ACCT-JTI" not in result.stdout

    # Reverse: account JWT expires earlier -> account JWT expiry wins.
    earlier_account_jwt = _make_fake_jwt({"exp": 1799996400, "jti": "ACCT-EARLY"})
    result2, data2, _ = account_runtime(
        free_plan(), TEST_REQUEST_TOKEN=signing_jwt, TEST_JWT_VALUE=earlier_account_jwt
    )
    assert result2.returncode == 0
    assert data2["credential_expires_at"] == "2027-01-15T07:00:00+00:00"


def test_credential_expires_at_falls_back_to_material_expires_at(account_runtime):
    """Non-JWT tokens still surface expiresAt metadata when provided."""
    result, data, _ = account_runtime(TEST_TOKEN_EXPIRES_AT="1800000000")
    assert result.returncode == 0
    assert data["credential_expires_at"] == "2027-01-15T08:00:00+00:00"


def _strict_release(revision, *, individual, team, start, template=None):
    data = json.loads(json.dumps(BUILTIN_FIXTURE))
    mapping = {
        "account:bigmodel-individual-coding-plan": individual,
        "account:zai-individual-coding-plan": individual,
        "account:bigmodel-team-coding-plan": team,
        "account:zai-team-coding-plan": team,
        "account:bigmodel-start-plan": start,
        "account:zai-start-plan": start,
    }
    for rule in data["config"]["providerConfigRules"]["providerRules"]:
        if rule["providerId"] in mapping:
            rule["config"]["builtinModelIds"] = list(mapping[rule["providerId"]])
    if template is not None:
        for rule in data["config"]["providerConfigRules"]["templateRules"]:
            rule["config"]["builtinModelIds"] = list(template)
    return {
        "schemaVersion": 1,
        "revision": revision,
        "config": {
            "providerConfigRules": data["config"]["providerConfigRules"],
            "modelConfigRules": {},
        },
    }


def _endpoint_dir(home: Path, version: str, origin: str = "https://zcode.z.ai") -> Path:
    import hashlib

    digest = hashlib.sha256(origin.encode("utf-8")).hexdigest()[:32]
    return home / ".zcode/v2/runtime/provider/darwin-test" / version / f"endpoint-{digest}"


def _write_release(directory: Path, payload: dict) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "zcode-builtin.json"
    target.write_text(json.dumps(payload))
    return target


_PLATFORM = {"ZCODE_TEST_CLIENT_CONFIG_PLATFORM": "darwin-test"}


def _reset_task(runtime) -> None:
    pin = runtime.work / "zcode-model.json"
    if pin.exists():
        pin.unlink()
    for directory in runtime.work.glob("zcode-runtime-*"):
        shutil.rmtree(directory)


def test_effective_catalog_drives_query_and_new_task_prepare(account_runtime):
    """A newer validated cache replaces the install bundle for query and startup."""
    account_runtime.configure(
        desktop_default={
            "providerId": "account:bigmodel-individual-coding-plan",
            "modelId": "Catalog-Alt-Model",
            "options": {"reasoningLevel": "max"},
        }
    )
    current = _write_release(
        _endpoint_dir(account_runtime.home, "3.18.2"),
        _strict_release(
            48,
            individual=["GLM-5.3", "GLM-5.4"],
            team=["team-alt-model"],
            start=["candidate-only-model", "GLM-5.3-Flash"],
        ),
    )
    _write_release(
        _endpoint_dir(account_runtime.home, "9.9.9"),
        _strict_release(99, individual=["decoy-version-model"], team=["decoy-version-model"], start=["decoy-version-model"]),
    )
    _write_release(
        _endpoint_dir(account_runtime.home, "3.18.2", "https://example.test"),
        _strict_release(99, individual=["decoy-endpoint-model"], team=["decoy-endpoint-model"], start=["decoy-endpoint-model"]),
    )
    before = current.read_bytes()
    empty = {"code": 0, "data": {"plans": [], "balances": []}}
    cat_res, raw, catalog = account_runtime.catalog(empty, **_PLATFORM)
    assert cat_res.returncode == 0
    assert current.read_bytes() == before
    assert not (current.parent / "zcode-builtin-refresh.json").exists()
    assert "catalog_path" not in raw
    assert raw["builtin_catalog"] == {"source": "effective", "revision": 48}
    assert catalog["builtin_catalog"]["source"] == "effective"
    coding = catalog["providers"][1]
    assert [m["model"] for m in coding["models"]] == ["GLM-5.3", "GLM-5.4"]
    assert catalog["providers"][0]["models"] == []
    assert catalog["providers"][0]["known_models"] == ["candidate-only-model", "GLM-5.3-Flash"]
    assert catalog["default"]["plan"] == "individual-coding-plan"
    assert catalog["default"]["model"] == "GLM-5.4"
    assert catalog["default"]["reasoning"] == "high"
    blob = json.dumps(catalog)
    assert "decoy-version-model" not in blob and "decoy-endpoint-model" not in blob
    assert "candidate-only-model" not in [catalog["default"]["model"]]

    result, data, _ = account_runtime(empty, **_PLATFORM)
    assert result.returncode == 0
    assert data["selection"]["plan"] == "individual-coding-plan"
    assert data["selection"]["model"] == "GLM-5.4"
    assert data["selection"]["reasoning"] == "high"
    assert data["catalog_path"] == str(current)
    assert current.read_bytes() == before

    account_runtime.configure(
        desktop_default={
            "providerId": "account:bigmodel-individual-coding-plan",
            "modelId": "GLM-5.3-Flash",
            "options": {"reasoningLevel": "max"},
        }
    )
    _, _, mismatched = account_runtime.catalog(empty, **_PLATFORM)
    assert mismatched["default"]["model"] == "GLM-5.4"
    assert mismatched["default"]["reasoning"] == "high"

    account_runtime.configure(
        connection={
            "kind": "team-coding-plan",
            "organizationId": "ORG-SECRET-ID",
            "projectId": "PROJ-SECRET-ID",
        },
        desktop_default={
            "providerId": "account:bigmodel-individual-coding-plan",
            "modelId": "Catalog-Alt-Model",
            "options": {"reasoningLevel": "max"},
        },
    )
    _, _, team_catalog = account_runtime.catalog(empty, **_PLATFORM)
    assert [m["model"] for m in team_catalog["providers"][1]["models"]] == ["team-alt-model"]
    assert team_catalog["default"]["model"] == "team-alt-model"
    _reset_task(account_runtime)
    team_result, team_data, _ = account_runtime(empty, **_PLATFORM)
    assert team_result.returncode == 0
    assert team_data["selection"]["plan"] == "team-coding-plan"
    assert team_data["selection"]["model"] == "team-alt-model"


def test_catalog_release_missing_corrupt_override_and_revision(account_runtime):
    account_runtime.configure(
        desktop_default={
            "providerId": "account:bigmodel-individual-coding-plan",
            "modelId": "GLM-5.3",
            "options": {"reasoningLevel": "high"},
        }
    )
    empty = {"code": 0, "data": {"plans": [], "balances": []}}
    missing_res, missing_raw, missing = account_runtime.catalog(empty, **_PLATFORM)
    assert missing_res.returncode == 0
    assert missing_raw["builtin_catalog"]["source"] == "bundled"
    assert [m["model"] for m in missing["providers"][1]["models"]] == ["GLM-5.3", "GLM-5.3-Flash"]

    current = _write_release(
        _endpoint_dir(account_runtime.home, "3.18.2"),
        _strict_release(3, individual=["cache-older"], team=["cache-older"], start=["cache-older"]),
    )
    bundle = account_runtime.resources / "config/provider/zcode-builtin.json"
    bundle.write_text(json.dumps(_strict_release(
        9, individual=["bundle-newer"], team=["bundle-newer"], start=["bundle-newer"],
    )))
    _, newer_raw, newer = account_runtime.catalog(empty, **_PLATFORM)
    assert newer_raw["builtin_catalog"] == {"source": "bundled", "revision": 9}
    assert newer["providers"][1]["models"][0]["model"] == "bundle-newer"

    current.write_text(json.dumps(_strict_release(
        9, individual=["cache-conflict"], team=["cache-conflict"], start=["cache-conflict"],
    )))
    _, conflict_raw, conflict = account_runtime.catalog(empty, **_PLATFORM)
    assert conflict_raw["builtin_catalog"]["source"] == "bundled"
    assert conflict["providers"][1]["models"][0]["model"] == "bundle-newer"

    current.write_text(json.dumps(_strict_release(
        12, individual=["GLM-5.4"], team=["team-alt-model"], start=["candidate-only-model"],
    )))
    _, effective_raw, effective = account_runtime.catalog(empty, **_PLATFORM)
    assert effective_raw["builtin_catalog"] == {"source": "effective", "revision": 12}
    assert effective["providers"][1]["models"][0]["model"] == "GLM-5.4"
    assert effective["default"]["model"] == "GLM-5.4"

    current.write_text("{not-json")
    _, corrupt_raw, corrupt = account_runtime.catalog(empty, **_PLATFORM)
    assert corrupt_raw["builtin_catalog"]["source"] == "bundled"
    assert corrupt["providers"][1]["models"][0]["model"] == "bundle-newer"
    assert "Catalog-Alt-Model" not in json.dumps(corrupt)

    override = account_runtime.home / "override-builtin.json"
    override.write_text(json.dumps(_strict_release(
        1, individual=["override-alt-model"], team=["override-alt-model"], start=["override-alt-model"],
    )))
    _, override_raw, overridden = account_runtime.catalog(
        empty, ZCODE_BUILTIN_PROVIDER_CONFIG_FILE=str(override), **_PLATFORM,
    )
    assert override_raw["builtin_catalog"]["source"] == "override"
    assert overridden["providers"][1]["models"][0]["model"] == "override-alt-model"
    assert "bundle-newer" not in json.dumps(overridden)
    assert "GLM-5.4" not in json.dumps(overridden)


def test_start_plan_uses_only_live_capabilities(account_runtime):
    account_runtime.configure(
        desktop_default={
            "providerId": "account:bigmodel-individual-coding-plan",
            "modelId": "GLM-5.3",
            "options": {"reasoningLevel": "high"},
        }
    )
    current = _write_release(
        _endpoint_dir(account_runtime.home, "3.18.2"),
        _strict_release(
            48,
            individual=["GLM-5.3", "GLM-5.3-Flash"],
            team=["GLM-5.3"],
            start=["candidate-only-model", "GLM-5.2", "GLM-5-Turbo"],
            template=["Catalog-Alt-Model"],
        ),
    )
    granted = free_plan()
    granted["data"]["balances"] = [{
        "user_plan_id": "free",
        "capabilities": ["model:catalog-alt-model"],
        "show_name": "candidate-only-model",
        "remaining_units": 2,
    }]
    _, _, catalog = account_runtime.catalog(granted, **_PLATFORM)
    start = catalog["providers"][0]
    assert [m["model"] for m in start["models"]] == ["Catalog-Alt-Model"]
    assert "usable" not in start["models"][0]
    assert start["known_models"] == ["candidate-only-model", "GLM-5.2", "GLM-5-Turbo"]
    assert start["models"][0]["policy"] == "deny"
    assert catalog["default"]["plan"] == "individual-coding-plan"
    assert catalog["default"]["model"] == "GLM-5.3-Flash"
    result, data, _ = account_runtime(granted, **_PLATFORM)
    assert result.returncode == 0
    assert data["selection"]["plan"] == "individual-coding-plan"
    assert data["selection"]["model"] == "GLM-5.3-Flash"
    assert current.read_bytes()

    conflict = free_plan()
    conflict["data"]["balances"] = [{
        "user_plan_id": "free",
        "capabilities": ["model:glm-5.3-flash"],
        "show_name": "GLM-5.2",
    }]
    # Flash is a template/coding id, so the capability normalizes, but GLM-5.2
    # is only a display name here and must not be added.
    current.write_text(json.dumps(_strict_release(
        48,
        individual=["GLM-5.3", "GLM-5.3-Flash"],
        team=["GLM-5.3"],
        start=["GLM-5.2", "GLM-5-Turbo"],
        template=["GLM-5.3-Flash"],
    )))
    _, _, conflict_catalog = account_runtime.catalog(conflict, **_PLATFORM)
    assert [m["model"] for m in conflict_catalog["providers"][0]["models"]] == ["GLM-5.3-Flash"]

    display_only = free_plan()
    display_only["data"]["balances"] = [{
        "user_plan_id": "free",
        "capabilities": [],
        "show_name": "Anything Goes",
    }]
    _, _, display_catalog = account_runtime.catalog(display_only, **_PLATFORM)
    assert display_catalog["providers"][0]["availability"] == "no_entitlement"
    assert display_catalog["providers"][0]["models"] == []
    assert display_catalog["default"]["plan"] == "individual-coding-plan"
    assert display_catalog["default"]["model"] == "GLM-5.3-Flash"

    unlisted = free_plan()
    unlisted["data"]["balances"] = [{
        "user_plan_id": "free",
        "capabilities": ["model:granted-unlisted"],
        "show_name": "GLM-5.2",
    }]
    _, _, unlisted_catalog = account_runtime.catalog(unlisted, **_PLATFORM)
    assert [m["model"] for m in unlisted_catalog["providers"][0]["models"]] == ["granted-unlisted"]
    assert unlisted_catalog["providers"][0]["models"][0]["allowed"] is False
    assert unlisted_catalog["default"]["plan"] == "individual-coding-plan"
    assert unlisted_catalog["default"]["model"] == "GLM-5.3-Flash"
    _reset_task(account_runtime)
    unlisted_result, unlisted_data, _ = account_runtime(unlisted, **_PLATFORM)
    assert unlisted_result.returncode == 0
    assert unlisted_data["selection"]["plan"] == "individual-coding-plan"
    assert unlisted_data["selection"]["model"] == "GLM-5.3-Flash"


def test_exhausted_start_plan_quota_falls_back_without_hiding_the_grant(account_runtime):
    account_runtime.configure(
        desktop_default={
            "providerId": "account:bigmodel-individual-coding-plan",
            "modelId": "GLM-5.3",
            "options": {"reasoningLevel": "high"},
        }
    )
    envelope = free_plan()
    envelope["data"]["balances"] = [{
        "user_plan_id": "free",
        "capabilities": ["model:glm-5.3-flash"],
        "show_name": "GLM-5.2",
        "remaining_units": 0,
        "expires_at": 4000,
    }]
    _, _, catalog = account_runtime.catalog(envelope, **_PLATFORM)
    start = catalog["providers"][0]
    assert start["availability"] == "quota_exhausted"
    assert start["models"][0]["model"] == "GLM-5.3-Flash"
    assert start["models"][0]["usable"] is False
    assert "4000" in start["availability_detail"]
    assert "GLM-5.2" not in [m["model"] for m in start["models"]]
    assert catalog["default"]["plan"] == "individual-coding-plan"
    assert catalog["default"]["model"] == "GLM-5.3-Flash"
    result, data, _ = account_runtime(envelope, **_PLATFORM)
    assert result.returncode == 0
    assert data["selection"]["plan"] == "individual-coding-plan"
    assert data["selection"]["model"] == "GLM-5.3-Flash"
    assert data["selection"]["start_status"] == "unavailable"


def test_unreadable_account_still_reports_effective_candidates(account_runtime):
    _write_release(
        _endpoint_dir(account_runtime.home, "3.18.2"),
        _strict_release(
            48,
            individual=["Catalog-Alt-Model"],
            team=["team-alt-model"],
            start=["candidate-only-model"],
        ),
    )
    _, raw, catalog = account_runtime.catalog(free_plan(), TEST_LOGIN_PROVIDER="__NONE__", **_PLATFORM)
    assert raw["builtin_catalog"]["source"] == "effective"
    assert catalog["account"]["status"] == "not_logged_in"
    assert catalog["providers"][0]["availability"] == "account_unavailable"
    assert [m["model"] for m in catalog["providers"][1]["models"]] == ["Catalog-Alt-Model"]
    assert catalog["default"]["status"] == "unknown"
    assert catalog["default"]["model"] is None


def test_missing_coding_plan_rule_does_not_authorize_template_models(account_runtime):
    release = _strict_release(
        48,
        individual=["should-not-remain"],
        team=["team-alt-model"],
        start=["candidate-only-model"],
        template=["template-only-model"],
    )
    rules = release["config"]["providerConfigRules"]["providerRules"]
    release["config"]["providerConfigRules"]["providerRules"] = [
        rule for rule in rules if "individual-coding-plan" not in rule["providerId"]
    ]
    _write_release(_endpoint_dir(account_runtime.home, "3.18.2"), release)
    empty = {"code": 0, "data": {"plans": [], "balances": []}}
    _, _, catalog = account_runtime.catalog(empty, **_PLATFORM)
    assert catalog["providers"][1]["models"] == []
    assert catalog["providers"][1]["known_models"] == []
    assert "template-only-model" not in json.dumps(catalog)
    assert catalog["default"]["status"] == "unavailable"
    result, data, _ = account_runtime(empty, **_PLATFORM)
    assert result.returncode != 0
    assert data is None
    err_payload = json.loads(result.stderr.strip().splitlines()[-1])
    assert err_payload["error_code"] == "model_not_in_catalog"


def test_live_grant_rank_and_glm_53_refusal(account_runtime):
    """GLM-5.4 wins when both are granted; Flash-only stays Flash; GLM-5.3 never starts."""
    account_runtime.configure(
        desktop_default={
            "providerId": "account:bigmodel-individual-coding-plan",
            "modelId": "GLM-5.3",
            "options": {"reasoningLevel": "max"},
        }
    )
    _write_release(
        _endpoint_dir(account_runtime.home, "3.18.2"),
        _strict_release(
            48,
            individual=["GLM-5.4", "GLM-5.3", "GLM-5.3-Flash"],
            team=["GLM-5.3"],
            start=["GLM-5.4", "GLM-5.3-Flash", "GLM-5.2"],
        ),
    )
    both = free_plan()
    both["data"]["balances"] = [{
        "user_plan_id": "free",
        "capabilities": ["model:glm-5.3-flash", "model:glm-5.4"],
        "remaining_units": 4,
    }]
    _, _, both_catalog = account_runtime.catalog(both, **_PLATFORM)
    assert both_catalog["default"]["model"] == "GLM-5.4"
    assert both_catalog["default"]["plan"] == "start-plan"
    _reset_task(account_runtime)
    both_result, both_data, _ = account_runtime(both, **_PLATFORM)
    assert both_result.returncode == 0
    assert both_data["selection"]["model"] == "GLM-5.4"

    _, _, flash_catalog = account_runtime.catalog(free_plan(), **_PLATFORM)
    assert [m["model"] for m in flash_catalog["providers"][0]["models"]] == ["GLM-5.3-Flash"]
    assert "GLM-5.4" in flash_catalog["providers"][0]["known_models"]
    assert flash_catalog["default"]["model"] == "GLM-5.3-Flash"
    _reset_task(account_runtime)
    flash_result, flash_data, _ = account_runtime(free_plan(), **_PLATFORM)
    assert flash_result.returncode == 0
    assert flash_data["selection"]["model"] == "GLM-5.3-Flash"

    empty = {"code": 0, "data": {"plans": [], "balances": []}}
    _write_release(
        _endpoint_dir(account_runtime.home, "3.18.2"),
        _strict_release(
            49,
            individual=["GLM-5.3"],
            team=["GLM-5.3"],
            start=["GLM-5.4"],
        ),
    )
    _reset_task(account_runtime)
    _, _, denied_catalog = account_runtime.catalog(empty, **_PLATFORM)
    assert denied_catalog["default"]["model"] is None
    assert denied_catalog["default"]["availability"] == "no_compliant_model"
    denied, denied_data, work = account_runtime(empty, **_PLATFORM)
    assert denied.returncode != 0
    assert denied_data is None
    err_payload = json.loads(denied.stderr.strip().splitlines()[-1])
    assert err_payload["error_code"] == "no_compliant_model"
    assert "GLM-5.3" in err_payload["message"]
    assert not (work / "zcode-model.json").exists()

    (work / "zcode-model.json").write_text(json.dumps({
        "family": "bigmodel",
        "plan": "individual-coding-plan",
        "model": "GLM-5.3",
        "reasoning": "high",
    }))
    pinned, _, _ = account_runtime(empty, **_PLATFORM)
    assert pinned.returncode != 0
    pinned_err = json.loads(pinned.stderr.strip().splitlines()[-1])
    assert pinned_err["error_code"] == "model_policy_rejected"


def test_requested_model_uses_the_resolved_catalog_and_never_reselects(account_runtime):
    """An explicit model is checked before any model request and stays pinned."""
    bundle = account_runtime.resources / "config/provider/zcode-builtin.json"
    bundle.write_text(json.dumps(_strict_release(
        44,
        individual=["GLM-5.3", "GLM-5.3-Flash"],
        team=["GLM-5.3"],
        start=["GLM-5.3-Flash"],
    )))
    effective = _write_release(
        _endpoint_dir(account_runtime.home, "3.18.2"),
        _strict_release(
            48,
            individual=["GLM-5.4", "GLM-5.3", "GLM-5.3-Flash"],
            team=["GLM-5.3"],
            start=["GLM-5.4", "GLM-5.3-Flash"],
        ),
    )
    granted = free_plan()
    granted["data"]["balances"] = [{
        "user_plan_id": "free",
        "capabilities": ["model:glm-5.3-flash"],
        "remaining_units": 3,
    }]
    _, raw, catalog = account_runtime.catalog(granted, **_PLATFORM)
    assert raw["builtin_catalog"] == {"source": "effective", "revision": 48}
    assert [item["model"] for item in catalog["providers"][1]["models"]] == [
        "GLM-5.4", "GLM-5.3", "GLM-5.3-Flash",
    ]
    assert catalog["default"]["model"] == "GLM-5.3-Flash"
    assert catalog["default"]["plan"] == "start-plan"

    omitted, omitted_data, _ = account_runtime(granted, **_PLATFORM)
    assert omitted.returncode == 0
    assert omitted_data["selection"]["plan"] == "start-plan"
    assert omitted_data["selection"]["model"] == "GLM-5.3-Flash"
    assert omitted_data["catalog_path"] == str(effective)

    _reset_task(account_runtime)
    chosen, chosen_data, _ = account_runtime(granted, model="glm-5.4", **_PLATFORM)
    assert chosen.returncode == 0
    assert chosen_data["catalog_path"] == str(effective)
    assert chosen_data["selection"]["plan"] == "individual-coding-plan"
    assert chosen_data["selection"]["model"] == "GLM-5.4"
    personal = json.loads(Path(chosen_data["personal"]).read_text())
    assert personal["config"]["defaultModelSelection"]["modelId"] == "GLM-5.4"

    kept, kept_data, _ = account_runtime(granted, model="GLM-5.3-Flash", **_PLATFORM)
    assert kept.returncode == 0
    assert kept_data["selection"]["model"] == "GLM-5.4"
    assert kept_data["selection"]["plan"] == "individual-coding-plan"
    assert kept_data["catalog_path"] == str(effective)

    calls_before = account_runtime.token_calls.read_text(encoding="utf-8")
    effective.write_text(json.dumps(_strict_release(
        48,
        individual=["GLM-5.3-Flash"],
        team=["GLM-5.3"],
        start=["GLM-5.3-Flash"],
    )))
    lost, _, work = account_runtime(granted, model="GLM-5.4", **_PLATFORM)
    assert lost.returncode != 0
    lost_err = json.loads(lost.stderr.strip().splitlines()[-1])
    assert lost_err["error_code"] == "pinned_coding_plan_unavailable"
    assert account_runtime.token_calls.read_text(encoding="utf-8") == calls_before
    assert json.loads((work / "zcode-model.json").read_text())["model"] == "GLM-5.4"

    _reset_task(account_runtime)
    unknown, _, _ = account_runtime(granted, model="not-a-model", **_PLATFORM)
    assert unknown.returncode != 0
    unknown_err = json.loads(unknown.stderr.strip().splitlines()[-1])
    assert unknown_err["error_code"] == "model_unknown"
    assert not (work / "zcode-model.json").exists()

    denied, _, _ = account_runtime(granted, model="GLM-5.3", **_PLATFORM)
    assert denied.returncode != 0
    denied_err = json.loads(denied.stderr.strip().splitlines()[-1])
    assert denied_err["error_code"] == "model_policy_rejected"
    assert not (work / "zcode-model.json").exists()

    effective.write_text(json.dumps(_strict_release(
        48,
        individual=["GLM-5.3-Flash"],
        team=["GLM-5.3"],
        start=["GLM-5.3-Flash", "side-model"],
    )))
    missing_plan, _, _ = account_runtime(granted, model="side-model", **_PLATFORM)
    assert missing_plan.returncode != 0
    missing_err = json.loads(missing_plan.stderr.strip().splitlines()[-1])
    assert missing_err["error_code"] == "model_unavailable"
    assert "side-model" in missing_err["message"]

    override = account_runtime.home / "override-builtin.json"
    override.write_text(json.dumps(_strict_release(
        2,
        individual=["GLM-5.3-Flash"],
        team=["GLM-5.3-Flash"],
        start=["GLM-5.3-Flash"],
    )))
    overridden, overridden_data, _ = account_runtime(
        granted, ZCODE_BUILTIN_PROVIDER_CONFIG_FILE=str(override), **_PLATFORM,
    )
    assert overridden.returncode == 0
    assert overridden_data["catalog_path"] == str(override)
    assert overridden_data["selection"]["model"] == "GLM-5.3-Flash"

    effective.unlink()
    _reset_task(account_runtime)
    fallback, fallback_data, _ = account_runtime(granted, **_PLATFORM)
    assert fallback.returncode == 0
    assert fallback_data["catalog_path"] == str(bundle)
    assert fallback_data["selection"]["model"] == "GLM-5.3-Flash"


def test_linked_bigmodel_preferred_over_expired_direct_token(account_runtime):
    """Desktop 4.0.0 oauth:linked_bigmodel is preferred over stale oauth:bigmodel:access_token."""
    profile_calls = account_runtime.work / "profile-calls.txt"
    linked = json.dumps({
        "userId": "test-user",
        "customerId": "cust-linked-1",
        "accessToken": "LINKED-OAUTH-SECRET",
    })
    result, data, _ = account_runtime(
        free_plan(),
        TEST_DIRECT_ACCESS_TOKEN="EXPIRED-OAUTH-SECRET",
        TEST_LINKED_BIGMODEL=linked,
        TEST_REJECT_LOGIN_TOKENS="EXPIRED-OAUTH-SECRET",
        TEST_PROFILE_CALLS=str(profile_calls),
    )
    assert result.returncode == 0
    assert data["selection"]["plan"] == "start-plan"
    calls = [json.loads(line) for line in account_runtime.token_calls.read_text().splitlines()]
    assert calls[-1]["tokenTag"] == "linked"
    assert calls[-1]["accountId"] == "cust-linked-1"
    assert not profile_calls.exists()


def test_expired_bigmodel_token_auto_renews_via_oauth_profile_and_persists(account_runtime):
    """When BigModel rejects an expired token, Snow auto-renews via /api/v1/oauth/profile and writes back."""
    profile_calls = account_runtime.work / "profile-calls.txt"
    store_updates = account_runtime.work / "store-updates.jsonl"
    profile_payload = json.dumps({
        "code": 0,
        "data": {
            "user": {"user_id": "test-user"},
            "bigmodel": {
                "customer_id": "cust-refreshed-2",
                "access_token": "REFRESHED-OAUTH-SECRET",
            },
        },
    })
    # Start Plan: expired linked token -> auto-refreshes -> stays on Start Plan (no Coding Plan fallback)
    result, data, _ = account_runtime(
        free_plan(),
        TEST_DIRECT_ACCESS_TOKEN="EXPIRED-OAUTH-SECRET",
        TEST_LINKED_BIGMODEL=json.dumps({
            "userId": "test-user",
            "customerId": "cust-old",
            "accessToken": "EXPIRED-OAUTH-SECRET",
        }),
        TEST_SESSION_REVISION="rev-initial",
        TEST_REJECT_LOGIN_TOKENS="EXPIRED-OAUTH-SECRET",
        TEST_PROFILE_JSON=profile_payload,
        TEST_PROFILE_CALLS=str(profile_calls),
        TEST_STORE_UPDATES=str(store_updates),
    )
    assert result.returncode == 0
    assert data["selection"]["plan"] == "start-plan"
    assert len(profile_calls.read_text().splitlines()) == 1
    calls = [json.loads(line) for line in account_runtime.token_calls.read_text().splitlines()]
    assert [c["tokenTag"] for c in calls] == ["expired", "refreshed"]
    assert calls[-1]["accountId"] == "cust-refreshed-2"
    updates = [json.loads(line) for line in store_updates.read_text().splitlines()]
    assert len(updates) == 1
    assert updates[0]["expected"] == {
        "oauth:active_provider": "bigmodel",
        "oauth:session_revision": "rev-initial",
    }
    assert updates[0]["keys"] == ["oauth:linked_bigmodel", "oauth:session_revision"]
    assert updates[0]["linkedParsed"] == {
        "userId": "test-user",
        "customerId": "cust-refreshed-2",
        "accessToken": "REFRESHED-OAUTH-SECRET",
    }


def test_coding_plan_auto_renews_even_if_store_writeback_conflicts(account_runtime):
    """Coding Plan also auto-renews via /api/v1/oauth/profile and succeeds even on optimistic write conflict."""
    profile_payload = json.dumps({
        "code": 0,
        "data": {
            "user": {"user_id": "test-user"},
            "bigmodel": {
                "customer_id": "cust-coding-3",
                "access_token": "REFRESHED-OAUTH-SECRET",
            },
        },
    })
    empty_start = {"code": 0, "data": {"plans": [], "balances": []}}
    result, data, _ = account_runtime(
        empty_start,
        TEST_DIRECT_ACCESS_TOKEN="EXPIRED-OAUTH-SECRET",
        TEST_REJECT_LOGIN_TOKENS="EXPIRED-OAUTH-SECRET",
        TEST_PROFILE_JSON=profile_payload,
        TEST_STORE_CONFLICT="1",
    )
    assert result.returncode == 0
    assert data["selection"]["plan"] == "individual-coding-plan"
    calls = [json.loads(line) for line in account_runtime.token_calls.read_text().splitlines()]
    assert [c["tokenTag"] for c in calls] == ["expired", "refreshed"]


def test_profile_refresh_rejects_mismatched_user_id(account_runtime):
    """A /api/v1/oauth/profile response for a different user_id is rejected and never persisted."""
    store_updates = account_runtime.work / "store-updates.jsonl"
    wrong_user_payload = json.dumps({
        "code": 0,
        "data": {
            "user": {"user_id": "other-user"},
            "bigmodel": {
                "customer_id": "cust-other",
                "access_token": "REFRESHED-OAUTH-SECRET",
            },
        },
    })
    empty_start = {"code": 0, "data": {"plans": [], "balances": []}}
    result, data, _ = account_runtime(
        empty_start,
        TEST_DIRECT_ACCESS_TOKEN="EXPIRED-OAUTH-SECRET",
        TEST_REJECT_LOGIN_TOKENS="EXPIRED-OAUTH-SECRET",
        TEST_PROFILE_JSON=wrong_user_payload,
        TEST_STORE_UPDATES=str(store_updates),
    )
    assert result.returncode != 0
    assert data is None
    assert not store_updates.exists()


def test_zai_cn_login_with_linked_bigmodel_and_auto_link(account_runtime):
    """Desktop 4.0.0 zai_cn login works with cached or auto-fetched linked_bigmodel."""
    linked = json.dumps({
        "userId": "test-user",
        "customerId": "cust-cn-1",
        "accessToken": "LINKED-OAUTH-SECRET",
    })
    cat_res, _, catalog = account_runtime.catalog(
        free_plan(),
        TEST_LOGIN_PROVIDER="zai_cn",
        TEST_LINKED_BIGMODEL=linked,
    )
    assert cat_res.returncode == 0
    assert catalog["account"]["status"] == "logged_in"

    res1, data1, _ = account_runtime(
        free_plan(),
        TEST_LOGIN_PROVIDER="zai_cn",
        TEST_LINKED_BIGMODEL=linked,
    )
    assert res1.returncode == 0
    assert data1["selection"]["plan"] == "start-plan"

    # Without cached linked_bigmodel, prepareTask auto-fetches it via /api/v1/oauth/profile.
    _reset_task(account_runtime)
    profile_payload = json.dumps({
        "code": 0,
        "data": {
            "user": {"user_id": "test-user"},
            "bigmodel": {
                "customer_id": "cust-cn-auto",
                "access_token": "REFRESHED-OAUTH-SECRET",
            },
        },
    })
    res2, data2, _ = account_runtime(
        free_plan(),
        TEST_LOGIN_PROVIDER="zai_cn",
        TEST_PROFILE_JSON=profile_payload,
    )
    assert res2.returncode == 0
    assert data2["selection"]["plan"] == "start-plan"

    # Without cached linked_bigmodel and without bigmodel in profile, catalog stays family_mismatch
    # and prepareTask rejects with not_logged_in.
    _reset_task(account_runtime)
    cat_miss, _, catalog_miss = account_runtime.catalog(
        free_plan(),
        TEST_LOGIN_PROVIDER="zai",
    )
    assert cat_miss.returncode == 0
    assert catalog_miss["account"]["status"] == "family_mismatch"
    res3, data3, _ = account_runtime(
        free_plan(),
        TEST_LOGIN_PROVIDER="zai",
    )
    assert res3.returncode != 0
    assert data3 is None
    err3 = json.loads(res3.stderr.strip().splitlines()[-1])
    assert err3["error_code"] == "not_logged_in"
