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
    'oauth:bigmodel:user_info': '{"id":"test-user"}',
    'oauth:bigmodel:access_token': 'OAUTH-SECRET',
    'oauth:zai:user_info': '{"id":"test-user"}',
    'oauth:zai:access_token': 'OAUTH-SECRET',
    'zcodejwttoken': jwt,
  };
  return { load: async key => data[key] };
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
        JSON.stringify({ family: opts.family, origin: opts.origin, team: opts.team || null }) + '\\n'
      );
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


@pytest.mark.parametrize(
    "capabilities,show_name",
    [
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
    """When Start Plan grants only GLM-5.2, both catalog and task startup select GLM-5.2."""
    envelope = free_plan()
    envelope["data"]["balances"] = [
        {"user_plan_id": "free", "capabilities": ["model:glm-5.2", "model:glm-5-turbo"]}
    ]
    cat_res, _, catalog = account_runtime.catalog(envelope)
    assert cat_res.returncode == 0
    start_group = catalog["providers"][0]
    assert [m["model"] for m in start_group["models"]] == ["GLM-5.2", "GLM-5-Turbo"]
    assert catalog["default"]["plan"] == "start-plan"
    assert catalog["default"]["model"] == "GLM-5.2"
    assert catalog["default"]["status"] == "confirmed"

    result, data, _ = account_runtime(envelope)
    assert result.returncode == 0
    assert data["selection"]["plan"] == "start-plan"
    assert data["selection"]["model"] == "GLM-5.2"
    config = json.loads(Path(data["personal"]).read_text())["config"]
    provider = config["providerConfigRules"]["providerRules"][0]
    assert "GLM-5.2" in provider["config"]["personalModelIds"]
    rules = config["modelConfigRules"]["providerModelRules"]
    assert {r["modelId"] for r in rules if r["config"]["enabled"]} == {"GLM-5.2"}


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
    assert catalog["default"]["model"] == "GLM-5.3-Flash"
    assert catalog["default"]["status"] == "confirmed"

    result, data, _ = account_runtime(empty_start, TEST_LOGIN_PROVIDER=family)
    assert result.returncode == 0
    assert data["selection"]["family"] == family
    assert data["selection"]["plan"] == expected_plan
    assert data["selection"]["source_provider"] == f"account:{family}-{expected_plan}"
    assert data["selection"]["model"] == "GLM-5.3-Flash"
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
    if catalog_status == "query_failed":
        assert catalog["default"]["status"] == "recommended"
        assert catalog["default"]["availability"] == "query_failed"
        assert catalog["default"]["fallback"]["plan"] == "individual-coding-plan"
    else:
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
    assert [m["model"] for m in cat_http["providers"][1]["models"]] == ["GLM-5.3", "GLM-5.3-Flash"]
    assert cat_http["default"]["status"] == "recommended"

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
    assert cat_login["default"]["status"] == "recommended"
    assert cat_login["default"]["plan"] == "start-plan"
    assert cat_login["default"]["model"] == "GLM-5.3-Flash"

    # Missing JWT -> account_unavailable on Start Plan.
    res_jwt, _, cat_jwt = account_runtime.catalog(free_plan(), TEST_MISSING_JWT="1")
    assert res_jwt.returncode == 0
    assert cat_jwt["providers"][0]["availability"] == "account_unavailable"
    assert cat_jwt["default"]["status"] == "recommended"


def test_neither_plan_available_fails_with_recoverable_error(account_runtime):
    account_runtime.configure(has_connection=False)
    empty_start = {"code": 0, "data": {"plans": [], "balances": []}}
    cat_res, _, catalog = account_runtime.catalog(empty_start)
    assert cat_res.returncode == 0
    assert catalog["providers"][1]["availability"] == "connection_missing"
    assert [m["model"] for m in catalog["providers"][1]["models"]] == ["GLM-5.3", "GLM-5.3-Flash"]
    assert catalog["default"]["status"] == "unavailable"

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
