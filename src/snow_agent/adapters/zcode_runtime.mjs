// Use the installed Desktop libraries for account secrets and project-token refresh.
// stdout contains paths and model metadata only; credentials stay in private files.
import { createHash, randomUUID } from 'node:crypto';
import { readFileSync } from 'node:fs';
import fs from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const POLICY_FILE = path.join(
  path.dirname(fileURLToPath(import.meta.url)),
  '../core/delegation_model_policy.json',
);

const DEFAULT_ENDPOINT_ORIGIN = 'https://zcode.z.ai';
const RETIRED_BUILTIN_PROVIDER = 'builtin:zapi';

class SafeError extends Error {
  constructor(code, message) {
    super(message);
    this.code = code;
  }
}

async function nativeExport(root, name) {
  for (const file of await fs.readdir(root)) {
    if (!file.startsWith('chunk-') || !file.endsWith('.js')) continue;
    const filename = path.join(root, file);
    if (!(await fs.readFile(filename, 'utf8')).includes(`"${name}"`)) continue;
    const module = await import(pathToFileURL(filename).href);
    const value = Object.values(module).find(v => typeof v === 'function' && v.name === name);
    if (value) return value;
  }
  throw new Error(`ZCode Desktop does not export ${name}`);
}

async function readJsonOptional(filePath) {
  try {
    return JSON.parse(await fs.readFile(filePath, 'utf8'));
  } catch (error) {
    if (error && error.code === 'ENOENT') return null;
    throw error;
  }
}

function normalizeFamily(value) {
  return value === 'zai' ? 'zai' : 'bigmodel';
}

function isPathSegment(value) {
  const text = typeof value === 'string' ? value.trim() : '';
  return !!text && text !== '.' && text !== '..' && !/[\\/]/u.test(text);
}

export function resolveClientConfigPlatform(platform = process.platform, arch = process.arch) {
  const full = process.env.ZCODE_TEST_CLIENT_CONFIG_PLATFORM?.trim();
  if (full) return full;
  const target = process.env.ZCODE_TEST_RELEASE_TARGET?.trim()
    || ({ darwin: 'darwin', linux: 'linux', win32: 'windows' }[platform] ?? platform);
  const mapped = process.env.ZCODE_TEST_RELEASE_ARCH?.trim()
    || ({ x64: 'x86_64', arm64: 'aarch64' }[arch] ?? arch);
  return `${target}-${mapped}`;
}

export function endpointKeyForOrigin(origin) {
  const url = new URL(String(origin).trim());
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    throw new Error('unsupported origin');
  }
  return `endpoint-${createHash('sha256').update(url.origin).digest('hex').slice(0, 32)}`;
}

function dataRoot() {
  return process.env.ZCODE_DATA_BASE_DIR || process.env.HOME;
}

function activeBuiltinPath(appVersion, settings) {
  const platform = resolveClientConfigPlatform();
  const version = typeof appVersion === 'string' ? appVersion.trim() : '';
  if (!isPathSegment(platform) || !isPathSegment(version)) return null;
  const raw = typeof settings?.zcodeEndpointOrigin === 'string' && settings.zcodeEndpointOrigin.trim()
    ? settings.zcodeEndpointOrigin
    : DEFAULT_ENDPOINT_ORIGIN;
  let key;
  try {
    key = endpointKeyForOrigin(raw);
  } catch {
    return null;
  }
  return path.join(
    dataRoot(), '.zcode', 'v2', 'runtime', 'provider', platform, version, key, 'zcode-builtin.json',
  );
}

function isStrictRelease(data) {
  if (!data || typeof data !== 'object' || Array.isArray(data)) return false;
  if (Object.keys(data).some(key => !['schemaVersion', 'revision', 'config'].includes(key))) return false;
  if (data.schemaVersion !== 1 || typeof data.revision !== 'number' || !Number.isInteger(data.revision) || data.revision < 0) {
    return false;
  }
  const config = data.config;
  if (!config || typeof config !== 'object' || Array.isArray(config)) return false;
  if (Object.keys(config).some(key => !['providerConfigRules', 'modelConfigRules'].includes(key))) return false;
  if (!('providerConfigRules' in config) || !('modelConfigRules' in config)) return false;
  const rules = config.providerConfigRules?.providerRules;
  return !(Array.isArray(rules) && rules.some(rule => rule?.providerId === RETIRED_BUILTIN_PROVIDER));
}

function hasProviderRules(data) {
  return !!(data && typeof data === 'object' && data.config?.providerConfigRules);
}

async function readJsonAllowInvalid(filePath) {
  try {
    return JSON.parse(await fs.readFile(filePath, 'utf8'));
  } catch {
    return null;
  }
}

async function findBundledProvider(resources) {
  for (const candidate of [
    path.join(resources, 'config/provider/zcode-builtin.json'),
    path.join(resources, 'glm/provider/zcode-builtin.json'),
  ]) {
    try {
      await fs.access(candidate);
      return candidate;
    } catch {
      // try the next layout
    }
  }
  return null;
}

function chooseRelease(bundled, active) {
  const bundledStrict = isStrictRelease(bundled);
  const activeStrict = isStrictRelease(active);
  if (bundledStrict && activeStrict) {
    if (bundled.revision === active.revision && JSON.stringify(bundled) !== JSON.stringify(active)) {
      return { builtin: bundled, source: 'bundled', revision: bundled.revision, origin: 'bundled' };
    }
    if (active.revision > bundled.revision) {
      return { builtin: active, source: 'effective', revision: active.revision, origin: 'active' };
    }
    return { builtin: bundled, source: 'bundled', revision: bundled.revision, origin: 'bundled' };
  }
  if (activeStrict) return { builtin: active, source: 'effective', revision: active.revision, origin: 'active' };
  if (bundledStrict) return { builtin: bundled, source: 'bundled', revision: bundled.revision, origin: 'bundled' };
  if (hasProviderRules(bundled)) return { builtin: bundled, source: 'bundled', revision: null, origin: 'bundled' };
  return null;
}

async function loadBuiltinCatalog(resources, appVersion, settings) {
  const explicit = process.env.ZCODE_BUILTIN_PROVIDER_CONFIG_FILE?.trim();
  if (explicit) {
    const data = JSON.parse(await fs.readFile(explicit, 'utf8'));
    if (!isStrictRelease(data) && !hasProviderRules(data)) {
      throw new Error('invalid explicit ZCode catalog');
    }
    return {
      builtin: data,
      builtin_catalog: {
        source: 'override',
        revision: isStrictRelease(data) ? data.revision : null,
      },
      catalog_path: explicit,
    };
  }
  const bundledPath = await findBundledProvider(resources);
  const bundled = bundledPath ? await readJsonAllowInvalid(bundledPath) : null;
  const activePath = activeBuiltinPath(appVersion, settings);
  const active = activePath ? await readJsonAllowInvalid(activePath) : null;
  const chosen = chooseRelease(bundled, active);
  if (!chosen) throw new Error('ZCode catalog is unavailable');
  const catalogPath = chosen.origin === 'active' ? activePath : bundledPath;
  return {
    builtin: chosen.builtin,
    builtin_catalog: { source: chosen.source, revision: chosen.revision },
    catalog_path: catalogPath,
  };
}

export function extractBuiltinCatalog(builtin, family) {
  const pcr = builtin?.config?.providerConfigRules ?? {};
  const templateRules = Array.isArray(pcr.templateRules) ? pcr.templateRules : [];
  const providerRules = Array.isArray(pcr.providerRules) ? pcr.providerRules : [];
  const templateId = family === 'bigmodel' ? 'bigmodel-api' : 'zai-api';
  const template = templateRules.find(r => r?.templateId === templateId);
  const templateModels = Array.isArray(template?.config?.builtinModelIds)
    ? template.config.builtinModelIds.map(String)
    : [];
  const ruleModels = providerId => {
    const rule = providerRules.find(r => r?.providerId === providerId);
    const ids = rule?.config?.builtinModelIds;
    return Array.isArray(ids) ? ids.map(String).filter(Boolean) : [];
  };
  const startModels = ruleModels(`account:${family}-start-plan`);
  const individualModels = ruleModels(`account:${family}-individual-coding-plan`);
  const teamModels = ruleModels(`account:${family}-team-coding-plan`);
  const collected = [];
  for (const rule of [...providerRules, ...templateRules]) {
    const ids = rule?.config?.builtinModelIds;
    if (!Array.isArray(ids)) continue;
    for (const id of ids) if (id) collected.push(String(id));
  }
  const allNormalizationIds = [...new Set(collected)];
  return {
    templateId,
    templateModels,
    startModels,
    individualModels,
    teamModels,
    allNormalizationIds,
  };
}

export function resolveConnection(settings, family) {
  const conn = settings?.providerFamilyConnectionSelections?.[family];
  const kind = typeof conn?.kind === 'string' && conn.kind.trim() ? conn.kind.trim() : null;
  if (!kind) {
    return { kind: null, connected: false, status: 'connection_missing', team: null };
  }
  if (kind === 'individual-coding-plan') {
    return { kind, connected: true, status: 'connected', team: null };
  }
  if (kind === 'team-coding-plan') {
    if (!conn.organizationId || !conn.projectId) {
      return { kind, connected: false, status: 'connection_incomplete', team: null };
    }
    return {
      kind,
      connected: true,
      status: 'connected',
      team: { organizationId: conn.organizationId, projectId: conn.projectId },
    };
  }
  return { kind, connected: false, status: 'unsupported_connection', team: null };
}

export function inspectStartPlan(envelope, now, catalogIds = []) {
  if (!envelope || typeof envelope !== 'object' ||
      envelope.success === false || ![0, 200].includes(envelope.code ?? 0)) {
    return { status: 'query_failed', models: null, reason: 'balance_api_error' };
  }
  const allPlans = Array.isArray(envelope.data?.plans) ? envelope.data.plans : [];
  const startPlans = allPlans.filter(p =>
    p && ((!p.plan_id && !p.name) || /start[- ]plan/i.test(`${p.plan_id ?? ''} ${p.name ?? ''}`)));
  const activePlans = startPlans.filter(p =>
    p.status?.toLowerCase() === 'active' &&
    (!p.ends_at || Number(p.ends_at) > now));
  if (!activePlans.length) {
    const hasExpired = startPlans.some(p =>
      p.status?.toLowerCase() === 'expired' ||
      (p.ends_at !== undefined && p.ends_at !== null && Number(p.ends_at) <= now));
    return {
      status: hasExpired ? 'expired' : 'no_entitlement',
      models: [],
      reason: hasExpired ? 'plan_expired' : 'no_active_plan',
    };
  }
  // Authorization comes only from model: capabilities on an active plan.
  // Catalog ids fix letter case; a grant the catalog has not listed yet is kept.
  // show_name is display text and never adds a model. remaining_units, when
  // present, separates that grant from quota that is currently usable.
  const catalog = new Map(catalogIds.map(id => [String(id).toLowerCase(), String(id)]));
  const resolve = raw => catalog.get(String(raw).toLowerCase()) ?? String(raw);
  const usableById = new Map();
  let quotaRefreshesAt = null;
  for (const balance of envelope.data?.balances ?? []) {
    if (!balance || typeof balance !== 'object') continue;
    const associated = activePlans.filter(p => balance.user_plan_id && p.user_plan_id ?
      p.user_plan_id === balance.user_plan_id : p.plan_id === balance.plan_id);
    if (!associated.length) continue;
    const granted = [];
    for (const cap of balance.capabilities ?? []) {
      if (typeof cap !== 'string' || !cap.toLowerCase().startsWith('model:')) continue;
      const raw = cap.slice(6).trim();
      if (raw) granted.push(resolve(raw));
    }
    if (!granted.length) continue;
    const remaining = numericUnits(balance.remaining_units);
    const usable = remaining === null || remaining > 0;
    if (!usable) {
      const refresh = numericUnits(balance.expires_at);
      if (refresh !== null) quotaRefreshesAt = quotaRefreshesAt === null ? refresh : Math.min(quotaRefreshesAt, refresh);
    }
    for (const id of granted) usableById.set(id, usableById.get(id) === true || usable);
  }
  const models = [...usableById.keys()];
  const usableModels = models.filter(id => usableById.get(id));
  const refresh = quotaRefreshesAt === null ? {} : { quota_refreshes_at: quotaRefreshesAt };
  if (!models.length) {
    return { status: 'no_entitlement', models: [], usable_models: [], reason: 'no_model_capabilities' };
  }
  if (!usableModels.length) {
    return { status: 'quota_exhausted', models, usable_models: [], reason: 'quota_exhausted', ...refresh };
  }
  return { status: 'available', models, usable_models: usableModels, reason: null, ...refresh };
}

function numericUnits(value) {
  if (typeof value === 'number' && Number.isFinite(value)) return value;
  if (typeof value === 'string' && value.trim()) {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

export function startModels(envelope, now, catalogIds = []) {
  const result = inspectStartPlan(envelope, now, catalogIds);
  if (result.status === 'query_failed') return null;
  return Array.isArray(result.usable_models) ? result.usable_models : result.models;
}

export function loadDelegationPolicy() {
  return JSON.parse(readFileSync(POLICY_FILE, 'utf8'));
}

export function zcodeKey(value) {
  return String(value).trim().toLowerCase().replace(/[_-]+/g, ' ').split(/\s+/).filter(Boolean).join('-');
}

function policyRules(policy) {
  return policy || loadDelegationPolicy();
}

function isDenied(modelId, rules) {
  const key = zcodeKey(modelId);
  return (rules.zcode?.deny_exact || []).some(item => zcodeKey(item) === key);
}

function isListed(modelId, names) {
  const key = zcodeKey(modelId);
  return (names || []).some(item => zcodeKey(item) === key);
}

export function isPlanCompliant(modelId, plan, policy = null) {
  const rules = policyRules(policy);
  if (isDenied(modelId, rules)) return false;
  const planRule = rules.zcode?.plans?.[plan] || {};
  if (Array.isArray(planRule.allow)) return isListed(modelId, planRule.allow);
  if (plan === 'start-plan') return isListed(modelId, planRule.rank);
  return true;
}

function findNative(wanted, models) {
  const key = zcodeKey(wanted);
  return (models || []).find(item => typeof item === 'string' && zcodeKey(item) === key) || null;
}

function rankedLive(live, rules) {
  const rank = rules.zcode?.plans?.['start-plan']?.rank || [];
  const chosen = [];
  for (const wanted of rank) {
    const native = findNative(wanted, live);
    if (native && isPlanCompliant(native, 'start-plan', rules)) chosen.push(native);
  }
  return chosen;
}

function rejectPinned(model, plan, alternatives) {
  const listed = alternatives.length ? alternatives.join(', ') : 'none';
  throw new SafeError(
    'model_policy_rejected',
    `Pinned model ${model} is not allowed for ${plan}. Alternatives: ${listed}.`,
  );
}

export function chooseStartPlanModel(liveModels, pinnedModel = null, policy = null) {
  const rules = policyRules(policy);
  const live = Array.isArray(liveModels) ? liveModels.filter(item => typeof item === 'string' && item.trim()) : [];
  if (pinnedModel) {
    const native = findNative(pinnedModel, live);
    if (!native) return null;
    if (!isPlanCompliant(native, 'start-plan', rules)) {
      rejectPinned(native, 'start-plan', rankedLive(live, rules));
    }
    return native;
  }
  const ranked = rankedLive(live, rules);
  return ranked.length ? ranked[0] : null;
}

export function chooseCodingPlanModel(
  codingModels, family, plan, desktopDefault = null, pinnedModel = null, policy = null,
) {
  const rules = policyRules(policy);
  const models = Array.isArray(codingModels)
    ? codingModels.filter(item => typeof item === 'string' && item.trim())
    : [];
  const compliant = models.filter(item => isPlanCompliant(item, plan, rules));
  if (pinnedModel) {
    const native = findNative(pinnedModel, models);
    if (!native) return null;
    if (!isPlanCompliant(native, plan, rules)) rejectPinned(native, plan, compliant);
    return native;
  }
  const planRule = rules.zcode?.plans?.[plan] || {};
  if (Array.isArray(planRule.prefer) && planRule.prefer.length) {
    for (const wanted of planRule.prefer) {
      const native = findNative(wanted, compliant);
      if (native) return native;
    }
    return null;
  }
  const desktopProvider = desktopDefault?.providerId;
  const desktopModel = desktopDefault?.modelId;
  if (desktopProvider === `account:${family}-${plan}` && typeof desktopModel === 'string') {
    const native = findNative(desktopModel, compliant);
    if (native) return native;
  }
  return compliant[0] || null;
}

export function classifyRequestedModel(requested, {
  liveStartModels,
  startStatus,
  codingModels,
  codingPlan,
  codingConnected,
  catalogIds,
  policy = null,
}) {
  const rules = policyRules(policy);
  const startNative = findNative(requested, liveStartModels || []);
  if (startNative && isPlanCompliant(startNative, 'start-plan', rules)) {
    return { plan: 'start-plan', model: startNative };
  }
  const codingNative = codingConnected ? findNative(requested, codingModels) : null;
  if (startNative && !isPlanCompliant(startNative, 'start-plan', rules)) {
    if (!(codingNative && isPlanCompliant(codingNative, codingPlan, rules))) {
      rejectPinned(startNative, 'start-plan', rankedLive(liveStartModels || [], rules));
    }
  }
  if (codingConnected && codingPlan) {
    if (codingNative && isPlanCompliant(codingNative, codingPlan, rules)) {
      return { plan: codingPlan, model: codingNative };
    }
    if (codingNative) {
      const compliant = (codingModels || []).filter(item => isPlanCompliant(item, codingPlan, rules));
      rejectPinned(codingNative, codingPlan, compliant);
    }
  }
  const known = findNative(requested, catalogIds || []);
  if (isDenied(requested, rules)) {
    const plan = codingConnected ? codingPlan : 'start-plan';
    const alternatives = codingConnected
      ? (codingModels || []).filter(item => isPlanCompliant(item, plan, rules))
      : rankedLive(liveStartModels || [], rules);
    rejectPinned(known || requested, plan, alternatives);
  }
  if (!known && !startNative) {
    throw new SafeError('model_unknown', `Model ${requested} is not in the ZCode catalog.`);
  }
  const why = startStatus === 'query_failed'
    ? 'Start Plan entitlement could not be confirmed'
    : startStatus === 'quota_exhausted'
      ? 'Start Plan quota is exhausted'
      : startStatus === 'expired'
        ? 'Start Plan is expired'
        : codingConnected
          ? `it is not listed for the connected ${codingPlan}`
          : 'no supported Coding Plan is connected and Start Plan does not grant it';
  throw new SafeError(
    'model_unavailable',
    `Model ${known || requested} is not available for this account: ${why}.`,
  );
}

function summarizeDesktopDefault(personal) {
  const sel = personal?.config?.defaultModelSelection;
  if (!sel || typeof sel !== 'object') return null;
  return {
    provider_id: typeof sel.providerId === 'string' ? sel.providerId : null,
    model_id: typeof sel.modelId === 'string' ? sel.modelId : null,
    reasoning: typeof sel.options?.reasoningLevel === 'string' ? sel.options.reasoningLevel : null,
  };
}

function makeRequest(sourceHeaders) {
  return async (url, init = {}) => {
    const response = await fetch(url, {
      ...init,
      headers: { ...sourceHeaders, ...init.headers },
      signal: AbortSignal.timeout(15000),
    });
    if (!response.ok) throw new Error(`ZCode account request failed (HTTP ${response.status})`);
    return response.json();
  };
}

export function decodeJwtExpMs(token) {
  if (typeof token !== 'string') return null;
  const parts = token.split('.');
  if (parts.length !== 3) return null;
  try {
    const payload = JSON.parse(Buffer.from(parts[1], 'base64url').toString('utf8'));
    const exp = Number(payload?.exp);
    if (!Number.isFinite(exp) || exp <= 0) return null;
    return exp > 1e12 ? exp : exp * 1000;
  } catch {
    return null;
  }
}

export function normalizeExpiresAtMs(value) {
  if (value === null || value === undefined || value === '') return null;
  if (typeof value === 'number') {
    if (!Number.isFinite(value) || value <= 0) return null;
    return value > 1e12 ? value : value * 1000;
  }
  if (typeof value === 'string') {
    const numeric = Number(value);
    if (Number.isFinite(numeric) && numeric > 0) {
      return numeric > 1e12 ? numeric : numeric * 1000;
    }
    const parsed = Date.parse(value);
    return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
  }
  return null;
}

export function formatUtcIso(ms) {
  if (!Number.isFinite(ms) || ms <= 0) return null;
  return new Date(ms).toISOString().replace(/\.\d{3}Z$/, '+00:00');
}

function earliestExpiryMs(candidates) {
  const valid = candidates.filter(v => Number.isFinite(v) && v > 0);
  return valid.length ? Math.min(...valid) : null;
}

export function parseLinkedBigModel(raw, zcodeUserId) {
  if (!raw || typeof raw !== 'string' || !zcodeUserId) return null;
  try {
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object') return null;
    if (typeof parsed.userId !== 'string' || parsed.userId !== zcodeUserId) return null;
    const customerId = typeof parsed.customerId === 'string' ? parsed.customerId.trim() : '';
    const accessToken = typeof parsed.accessToken === 'string' ? parsed.accessToken.trim() : '';
    if (!customerId || !accessToken) return null;
    return { customerId, accessToken };
  } catch {
    return null;
  }
}

export function resolveAccountMaterial(snapshot, family) {
  const loginProvider = typeof snapshot?.loginProvider === 'string' && snapshot.loginProvider.trim()
    ? snapshot.loginProvider.trim()
    : null;
  const jwt = typeof snapshot?.jwt === 'string' && snapshot.jwt.trim() ? snapshot.jwt.trim() : null;
  const sessionRevision = typeof snapshot?.sessionRevision === 'string' && snapshot.sessionRevision.trim()
    ? snapshot.sessionRevision.trim()
    : null;
  if (!loginProvider) {
    return {
      status: 'not_logged_in',
      loginProvider: null,
      zcodeUserId: '',
      accountId: '',
      accessToken: null,
      fallbackAccessToken: null,
      jwt,
      sessionRevision,
      canAutoLinkBigModel: false,
    };
  }
  let zcodeUserId = '';
  try {
    const profile = snapshot?.profileRaw ? JSON.parse(snapshot.profileRaw) : null;
    zcodeUserId = String(profile?.id || profile?.user_id || '').trim();
  } catch {
    zcodeUserId = '';
  }
  if (!zcodeUserId) {
    return {
      status: 'account_identity_unavailable',
      loginProvider,
      zcodeUserId: '',
      accountId: '',
      accessToken: null,
      fallbackAccessToken: null,
      jwt,
      sessionRevision,
      canAutoLinkBigModel: false,
    };
  }
  const directAccessToken = typeof snapshot?.directAccessToken === 'string' && snapshot.directAccessToken.trim()
    ? snapshot.directAccessToken.trim()
    : null;
  const linked = family === 'bigmodel'
    ? parseLinkedBigModel(snapshot?.linkedBigModelRaw, zcodeUserId)
    : null;
  const directMatch = loginProvider === family;
  const zaiCnMatch = family === 'zai' && loginProvider === 'zai_cn';
  const canAutoLinkBigModel = family === 'bigmodel'
    && !directMatch
    && !linked
    && (loginProvider === 'zai' || loginProvider === 'zai_cn')
    && Boolean(jwt);
  if (!directMatch && !linked && !zaiCnMatch) {
    return {
      status: 'family_mismatch',
      loginProvider,
      zcodeUserId,
      accountId: '',
      accessToken: null,
      fallbackAccessToken: null,
      jwt,
      sessionRevision,
      canAutoLinkBigModel,
    };
  }
  const accountId = linked?.customerId || zcodeUserId;
  const accessToken = linked?.accessToken || ((directMatch || zaiCnMatch) ? directAccessToken : null);
  const fallbackAccessToken = family === 'bigmodel'
    && directMatch
    && linked
    && directAccessToken
    && directAccessToken !== linked.accessToken
    ? directAccessToken
    : null;
  return {
    status: 'logged_in',
    loginProvider,
    zcodeUserId,
    accountId,
    accessToken,
    fallbackAccessToken,
    jwt,
    sessionRevision,
    canAutoLinkBigModel: false,
  };
}

async function loadAccountMaterial(store, family) {
  const loginProvider = await store.load('oauth:active_provider');
  if (!loginProvider) {
    return resolveAccountMaterial({ loginProvider: null }, family);
  }
  const safeLoad = key => Promise.resolve(store.load(key)).catch(() => null);
  const [profileRaw, jwt, directAccessToken, sessionRevision, linkedBigModelRaw] = await Promise.all([
    safeLoad(`oauth:${loginProvider}:user_info`),
    safeLoad('zcodejwttoken'),
    safeLoad(`oauth:${loginProvider}:access_token`),
    safeLoad('oauth:session_revision'),
    family === 'bigmodel' ? safeLoad('oauth:linked_bigmodel') : Promise.resolve(null),
  ]);
  return resolveAccountMaterial(
    { loginProvider, profileRaw, jwt, directAccessToken, sessionRevision, linkedBigModelRaw },
    family,
  );
}

export function parseProfileBigModelRefresh(envelope, expectedUserId) {
  if (!envelope || typeof envelope !== 'object' || envelope.code !== 0) return null;
  const data = envelope.data;
  if (!data || typeof data !== 'object') return null;
  const userId = String(data.user?.user_id ?? '').trim();
  if (!userId || userId !== expectedUserId) return null;
  const bigmodel = data.bigmodel;
  if (!bigmodel || typeof bigmodel !== 'object') return null;
  const customerId = String(bigmodel.customer_id ?? '').trim();
  const accessToken = String(bigmodel.access_token ?? '').trim();
  if (!customerId || !accessToken) return null;
  return { customerId, accessToken };
}

async function persistLinkedBigModel(store, { loginProvider, sessionRevision, userId, customerId, accessToken }) {
  if (typeof store?.updateMany !== 'function') {
    return { persisted: false, nextSessionRevision: null };
  }
  const nextSessionRevision = randomUUID();
  try {
    const updated = await store.updateMany(
      {
        'oauth:linked_bigmodel': JSON.stringify({ userId, customerId, accessToken }),
        'oauth:session_revision': nextSessionRevision,
      },
      {
        expected: {
          'oauth:active_provider': loginProvider,
          'oauth:session_revision': sessionRevision ?? null,
        },
      },
    );
    return updated
      ? { persisted: true, nextSessionRevision }
      : { persisted: false, nextSessionRevision: null };
  } catch {
    return { persisted: false, nextSessionRevision: null };
  }
}

async function queryCatalog(resources, appVersion) {
  // Strictly read-only: never creates temp dirs, never writes task config,
  // never launches zcode.cjs, never sends model requests, never prints secrets.
  const baseDir = dataRoot();
  const settings = (await readJsonOptional(path.join(baseDir, '.zcode/v2/setting.json'))) ?? {};
  const loaded = await loadBuiltinCatalog(resources, appVersion, settings);
  const builtin = loaded.builtin;
  const personal = await readJsonOptional(path.join(baseDir, '.zcode/v2/provider_config.json'));
  const family = normalizeFamily(settings.providerFamilyDomain);
  const catalog = extractBuiltinCatalog(builtin, family);
  const connection = resolveConnection(settings, family);
  const desktopDefault = summarizeDesktopDefault(personal);

  let accountStatus = 'account_unavailable';
  let startPlan = { status: 'account_unavailable', models: null, reason: 'account_unavailable' };

  try {
    const asar = path.join(resources, 'app.asar', 'out');
    const createStore = await nativeExport(path.join(asar, 'main'), 'createCredentialService');
    const buildHeaders = await nativeExport(path.join(asar, 'host'), 'buildZCodeSourceHeadersFromContext');
    const store = createStore();
    const account = await loadAccountMaterial(store, family);
    if (account.status === 'not_logged_in') {
      accountStatus = 'not_logged_in';
      startPlan = { status: 'account_unavailable', models: null, reason: 'not_logged_in' };
    } else if (account.status === 'family_mismatch') {
      accountStatus = 'family_mismatch';
      startPlan = { status: 'account_unavailable', models: null, reason: 'family_mismatch' };
    } else if (account.status === 'account_identity_unavailable') {
      accountStatus = 'account_unavailable';
      startPlan = { status: 'account_unavailable', models: null, reason: 'account_identity_unavailable' };
    } else {
      accountStatus = 'logged_in';
      const jwt = account.jwt;
      const telemetry = await readJsonOptional(path.join(baseDir, '.zcode/v2/telemetry-state.json'));
      if (!jwt) {
        startPlan = { status: 'account_unavailable', models: null, reason: 'missing_jwt' };
      } else if (!telemetry?.deviceMid) {
        startPlan = { status: 'account_unavailable', models: null, reason: 'missing_telemetry' };
      } else {
        const sourceHeaders = buildHeaders({
          appVersion,
          platform: process.platform,
          arch: process.arch,
          deviceMid: telemetry.deviceMid,
          clientLanguage: settings.locale || 'zh-CN',
          clientTimezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
        });
        const request = makeRequest(sourceHeaders);
        const endpoint = settings.zcodeEndpointOrigin || 'https://zcode.z.ai';
        try {
          const envelope = await request(
            `${endpoint}/api/v1/zcode-plan/billing/balance?app_version=${encodeURIComponent(appVersion)}`,
            { headers: { Authorization: `Bearer ${jwt}` } },
          );
          startPlan = inspectStartPlan(
            envelope,
            envelope.data?.server_time ?? Date.now() / 1000,
            catalog.allNormalizationIds,
          );
        } catch {
          startPlan = { status: 'query_failed', models: null, reason: 'balance_request_failed' };
        }
      }
    }
  } catch {
    accountStatus = 'account_unavailable';
    startPlan = { status: 'account_unavailable', models: null, reason: 'desktop_runtime_error' };
  }

  console.log(JSON.stringify({
    family,
    account_status: accountStatus,
    connection: {
      kind: connection.kind,
      connected: connection.connected,
      status: connection.status,
    },
    desktop_default: desktopDefault,
    builtin_catalog: loaded.builtin_catalog,
    builtin: {
      start_plan_models: catalog.startModels,
      individual_coding_plan_models: catalog.individualModels,
      team_coding_plan_models: catalog.teamModels,
      template_models: catalog.templateModels,
    },
    start_plan: startPlan,
  }));
}

async function prepareTask(resources, directory, pinnedFile, appVersion, requestedModel) {
  const privateDir = await fs.mkdtemp(path.join(directory, 'zcode-runtime-'));
  await fs.chmod(privateDir, 0o700);
  try {
    const asar = path.join(resources, 'app.asar', 'out');
    const createStore = await nativeExport(path.join(asar, 'main'), 'createCredentialService');
    const Client = await nativeExport(path.join(asar, 'host'), 'ProjectAccessTokenClient');
    const buildHeaders = await nativeExport(path.join(asar, 'host'), 'buildZCodeSourceHeadersFromContext');
    const store = createStore();
    const baseDir = dataRoot();
    const settings = (await readJsonOptional(path.join(baseDir, '.zcode/v2/setting.json'))) ?? {};
    const loaded = await loadBuiltinCatalog(resources, appVersion, settings);
    const builtin = loaded.builtin;
    const personal = (await readJsonOptional(path.join(baseDir, '.zcode/v2/provider_config.json'))) ?? {};
    const family = normalizeFamily(settings.providerFamilyDomain);
    const account = await loadAccountMaterial(store, family);
    if (account.status === 'not_logged_in') {
      throw new SafeError('not_logged_in', 'The selected ZCode account family is not logged in.');
    }
    if (account.status === 'account_identity_unavailable') {
      throw new SafeError('account_identity_unavailable', 'The ZCode account identity is unavailable.');
    }
    if (account.status === 'family_mismatch' && !account.canAutoLinkBigModel) {
      throw new SafeError('not_logged_in', 'The selected ZCode account family is not logged in.');
    }
    const jwt = account.jwt;
    const telemetry = await readJsonOptional(path.join(baseDir, '.zcode/v2/telemetry-state.json'));
    if (!telemetry?.deviceMid) {
      throw new SafeError('account_unavailable', 'The ZCode device telemetry state is unavailable.');
    }
    const sourceHeaders = buildHeaders({
      appVersion,
      platform: process.platform,
      arch: process.arch,
      deviceMid: telemetry.deviceMid,
      clientLanguage: settings.locale || 'zh-CN',
      clientTimezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    });
    let observedTokenExpiresAtMs = null;
    const rawRequest = makeRequest(sourceHeaders);
    const request = async (url, init = {}) => {
      const response = await rawRequest(url, init);
      if (typeof url === 'string' && url.includes('/access_tokens') && response?.data) {
        const expMs = normalizeExpiresAtMs(response.data.expiresAt);
        const inSec = Number(response.data.expiresIn);
        const fromInMs = Number.isFinite(inSec) && inSec > 0 ? Date.now() + inSec * 1000 : null;
        const candidate = expMs && fromInMs ? Math.min(expMs, fromInMs) : (expMs ?? fromInMs);
        if (candidate) observedTokenExpiresAtMs = candidate;
      }
      return response;
    };
    const endpoint = settings.zcodeEndpointOrigin || 'https://zcode.z.ai';
    let profileRefreshed = false;
    const refreshBigModelAccess = async () => {
      if (profileRefreshed || family !== 'bigmodel' || !jwt) return false;
      profileRefreshed = true;
      try {
        const envelope = await request(
          `${endpoint}/api/v1/oauth/profile`,
          { headers: { Authorization: `Bearer ${jwt}` } },
        );
        const refreshed = parseProfileBigModelRefresh(envelope, account.zcodeUserId);
        if (!refreshed) return false;
        const persisted = await persistLinkedBigModel(store, {
          loginProvider: account.loginProvider,
          sessionRevision: account.sessionRevision,
          userId: account.zcodeUserId,
          customerId: refreshed.customerId,
          accessToken: refreshed.accessToken,
        });
        account.accountId = refreshed.customerId;
        account.accessToken = refreshed.accessToken;
        if (persisted.nextSessionRevision) {
          account.sessionRevision = persisted.nextSessionRevision;
        }
        return true;
      } catch {
        return false;
      }
    };
    if (account.status === 'family_mismatch' && account.canAutoLinkBigModel) {
      if (await refreshBigModelAccess()) {
        account.status = 'logged_in';
      } else {
        throw new SafeError('not_logged_in', 'The selected ZCode account family is not logged in.');
      }
    }
    const origin = family === 'bigmodel' ? 'https://bigmodel.cn' : 'https://chat.z.ai';
    const resolveProjectAccessToken = async ({ team = null, throwOnFailure = false } = {}) => {
      const tryOnce = async (loginToken, acctId) => {
        if (!loginToken || !acctId) return { ok: false, error: null, material: null };
        const client = new Client({ locationStore: store, request });
        try {
          const material = await client.resolve({
            origin,
            family,
            loginToken,
            accountId: acctId,
            ...(team ? { team } : {}),
          });
          return { ok: Boolean(material?.token), error: null, material };
        } catch (error) {
          return { ok: false, error, material: null };
        }
      };
      let attempt = await tryOnce(account.accessToken, account.accountId);
      if (attempt.ok) return attempt.material;
      if (await refreshBigModelAccess()) {
        attempt = await tryOnce(account.accessToken, account.accountId);
        if (attempt.ok) return attempt.material;
      }
      if (account.fallbackAccessToken) {
        const fallback = await tryOnce(account.fallbackAccessToken, account.zcodeUserId);
        if (fallback.ok) return fallback.material;
      }
      if (throwOnFailure && attempt.error) throw attempt.error;
      return null;
    };
    let pinned;
    try { pinned = JSON.parse(await fs.readFile(pinnedFile, 'utf8')); }
    catch (error) { if (error.code !== 'ENOENT') throw error; }
    if (pinned && pinned.family !== family) {
      throw new SafeError('account_family_changed', 'The ZCode account family changed since this task was pinned.');
    }
    const defaultSelection = personal?.config?.defaultModelSelection;
    const catalog = extractBuiltinCatalog(builtin, family);
    const connection = resolveConnection(settings, family);
    let selection;
    let key;
    // The headless CLI enforces client request signing on z.ai endpoints, and
    // its credential parser only accepts project-access JWTs (<id>.<secret> or
    // token_use=project_access); the three-part account JWT is rejected before
    // any request ("invalid-config"). The task therefore sends the account JWT
    // as the Authorization header — the CLI never overrides an existing
    // Authorization header — and keeps a project-access token in access.apiKey
    // purely to satisfy the signing handshake. Both stay in the 0600 private
    // provider config; nothing is printed.
    let signingKey;
    let credentialExpiresAtMs = null;
    let startStatus = pinned?.start_status || 'not_checked';
    let liveStartModels = [];
    let requestedChoice = null;
    const requested = !pinned && typeof requestedModel === 'string' && requestedModel.trim()
      ? requestedModel.trim()
      : null;
    if (!pinned || pinned.plan === 'start-plan') {
      let inspection;
      try {
        if (!jwt) {
          inspection = { status: 'query_failed', models: null, reason: 'missing_jwt' };
        } else {
          const envelope = await request(
            `${endpoint}/api/v1/zcode-plan/billing/balance?app_version=${encodeURIComponent(appVersion)}`,
            { headers: { Authorization: `Bearer ${jwt}` } },
          );
          inspection = inspectStartPlan(
            envelope,
            envelope.data?.server_time ?? Date.now() / 1000,
            catalog.allNormalizationIds,
          );
        }
      } catch {
        inspection = { status: 'query_failed', models: null, reason: 'balance_request_failed' };
      }
      startStatus = inspection.status === 'query_failed'
        ? 'query_failed'
        : (inspection.status === 'available' ? 'available' : 'unavailable');
      liveStartModels = Array.isArray(inspection.usable_models) ? inspection.usable_models : [];
      if (requested) {
        const codingPlan = connection.connected ? connection.kind : null;
        const codingConnected = codingPlan === 'individual-coding-plan' || codingPlan === 'team-coding-plan';
        requestedChoice = classifyRequestedModel(requested, {
          liveStartModels,
          startStatus: inspection.status,
          codingModels: codingPlan === 'team-coding-plan' ? catalog.teamModels : catalog.individualModels,
          codingPlan,
          codingConnected,
          catalogIds: catalog.allNormalizationIds,
        });
      }
      if ((!requestedChoice || requestedChoice.plan === 'start-plan') && liveStartModels.length && jwt) {
        const model = requestedChoice
          ? requestedChoice.model
          : chooseStartPlanModel(liveStartModels, pinned?.model ?? null);
        if (model) {
          let signing = await resolveProjectAccessToken({ team: null, throwOnFailure: false });
          if (!signing?.token && connection.team) {
            signing = await resolveProjectAccessToken({ team: connection.team, throwOnFailure: false });
          }
          // Without a signing credential the CLI rejects the generated
          // configuration before any request; leave the round to the
          // connected Coding Plan instead (unless pinned to Start Plan).
          if (signing?.token) {
            selection = {
              family,
              plan: 'start-plan',
              source_provider: `account:${family}-start-plan`,
              provider: `snow-${family}-start-plan`,
              model,
              reasoning: pinned?.reasoning || 'high',
            };
            key = jwt;
            signingKey = signing.token;
            const signingExp = decodeJwtExpMs(signing.token)
              ?? normalizeExpiresAtMs(signing.expiresAt)
              ?? observedTokenExpiresAtMs;
            const jwtExp = decodeJwtExpMs(jwt);
            credentialExpiresAtMs = earliestExpiryMs([signingExp, jwtExp]);
          }
        }
      }
      if (pinned && !selection) {
        throw new SafeError(
          'pinned_start_plan_unavailable',
          'The pinned ZCode Start Plan or its model is no longer available.',
        );
      }
      if (requestedChoice?.plan === 'start-plan' && !selection) {
        const fallbackPlan = connection.connected ? connection.kind : null;
        const fallbackModels = fallbackPlan === 'team-coding-plan'
          ? catalog.teamModels
          : catalog.individualModels;
        const fallback = fallbackPlan === 'individual-coding-plan' || fallbackPlan === 'team-coding-plan'
          ? findNative(requestedChoice.model, fallbackModels)
          : null;
        if (fallback && isPlanCompliant(fallback, fallbackPlan)) {
          requestedChoice = { plan: fallbackPlan, model: fallback };
        } else {
          throw new SafeError(
            'model_unavailable',
            `Model ${requestedChoice.model} is granted by Start Plan but its request credential is unavailable, and the connected Coding Plan cannot serve that model.`,
          );
        }
      }
    }
    if (!selection) {
      const plan = pinned?.plan || (connection.connected ? connection.kind : null);
      if (!plan || !['individual-coding-plan', 'team-coding-plan'].includes(plan)) {
        throw new SafeError(
          'no_usable_plan',
          'Neither Start Plan nor a supported Coding Plan connection is available for this ZCode account.',
        );
      }
      if (plan === 'team-coding-plan' && (!connection.team || connection.kind !== 'team-coding-plan')) {
        throw new SafeError(
          pinned ? 'pinned_coding_plan_unavailable' : 'no_usable_plan',
          'The ZCode Team Coding Plan connection is missing organization or project details.',
        );
      }
      const codingModels = plan === 'team-coding-plan' ? catalog.teamModels : catalog.individualModels;
      const model = requestedChoice
        ? requestedChoice.model
        : chooseCodingPlanModel(codingModels, family, plan, defaultSelection, pinned?.model ?? null);
      if (!model) {
        if (pinned?.model) {
          throw new SafeError(
            'pinned_coding_plan_unavailable',
            'The pinned ZCode Coding Plan model is no longer available.',
          );
        }
        if (!codingModels.length) {
          throw new SafeError('model_not_in_catalog', 'The selected ZCode model is not in the native catalog.');
        }
        throw new SafeError(
          'no_compliant_model',
          `No compliant ${plan} model is available. Native models: ${codingModels.join(', ')}. Snow will not start a denied model.`,
        );
      }
      const material = await resolveProjectAccessToken({
        team: plan === 'team-coding-plan' ? connection.team : null,
        throwOnFailure: true,
      });
      if (!material?.token) {
        throw new SafeError(
          pinned ? 'pinned_coding_plan_unavailable' : 'coding_plan_token_unavailable',
          'The ZCode Coding Plan request credential is unavailable.',
        );
      }
      key = material.token;
      credentialExpiresAtMs = decodeJwtExpMs(material.token)
        ?? normalizeExpiresAtMs(material.expiresAt)
        ?? observedTokenExpiresAtMs;
      selection = {
        family,
        plan,
        source_provider: `account:${family}-${plan}`,
        provider: `snow-${family}-${plan}`,
        model,
        reasoning: pinned?.reasoning
          || (model === defaultSelection?.modelId && defaultSelection?.providerId === `account:${family}-${plan}`
            ? defaultSelection?.options?.reasoningLevel
            : null)
          || 'high',
      };
    }
    selection.start_status = startStatus;
    const allowedModels = selection.plan === 'start-plan'
      ? [...new Set([...catalog.startModels, ...catalog.templateModels, ...liveStartModels])]
      : (selection.plan === 'team-coding-plan' ? catalog.teamModels : catalog.individualModels);
    if (!allowedModels.includes(selection.model)) {
      throw new SafeError('model_not_in_catalog', 'The selected ZCode model is not in the native catalog.');
    }
    const accountProvider = builtin.config.providerConfigRules.providerRules.find(
      rule => rule.providerId === selection.source_provider,
    );
    if (!accountProvider?.config?.api) {
      throw new SafeError('provider_api_missing', 'The ZCode account provider API is absent from the native catalog.');
    }
    const ruleModelIds = [...new Set([...allowedModels, ...catalog.templateModels])];
    const modelRules = ruleModelIds.map(modelId => ({
      providerId: selection.provider,
      modelId,
      config: { enabled: modelId === selection.model },
    }));
    const personalModelIds = catalog.templateModels.includes(selection.model) ? [] : [selection.model];
    const config = {
      schemaVersion: 1,
      config: {
        providerOrder: [selection.provider],
        providerConfigRules: {
          providerRules: [{
            providerId: selection.provider,
            templateId: catalog.templateId,
            providerName: 'Snow ZCode account',
            config: {
              group: 'standard-personal',
              personalModelIds,
              modelOrder: [selection.model],
              access: { type: 'api-key', apiKey: signingKey ?? key },
              api: signingKey
                ? { ...accountProvider.config.api, headers: { Authorization: `Bearer ${key}` } }
                : accountProvider.config.api,
            },
          }],
        },
        modelConfigRules: { providerModelRules: modelRules, manualProviderModelRules: [] },
        defaultModelSelection: {
          providerId: selection.provider,
          modelId: selection.model,
          options: { reasoningLevel: selection.reasoning },
        },
      },
    };
    const file = path.join(privateDir, 'provider_config.json');
    await fs.writeFile(file, JSON.stringify(config), { mode: 0o600 });
    await fs.writeFile(pinnedFile, JSON.stringify(selection), { mode: 0o600 });
    console.log(JSON.stringify({
      directory: privateDir,
      personal: file,
      selection,
      start_status: startStatus,
      app_version: appVersion,
      credential_expires_at: credentialExpiresAtMs ? formatUtcIso(credentialExpiresAtMs) : null,
      catalog_path: loaded.catalog_path,
    }));
  } catch (error) {
    await fs.rm(privateDir, { recursive: true, force: true });
    // Native failures may contain request material; never print their raw messages.
    if (error instanceof SafeError) {
      console.error(JSON.stringify({ error_code: error.code, message: error.message }));
    } else {
      console.error(JSON.stringify({
        error_code: 'account_preparation_failed',
        message: 'ZCode account preparation failed; verify the desktop login and Coding Plan connection.',
      }));
    }
    process.exitCode = 1;
  }
}

async function main() {
  const args = process.argv.slice(2);
  if (args[0] === '--catalog') {
    const [resources, appVersion] = args.slice(1);
    try {
      await queryCatalog(resources, appVersion || 'unknown');
    } catch {
      console.error(JSON.stringify({
        error_code: 'catalog_query_failed',
        message: 'ZCode catalog query failed.',
      }));
      process.exitCode = 1;
    }
    return;
  }
  const [resources, directory, pinnedFile, appVersion, requestedModel] = args;
  await prepareTask(resources, directory, pinnedFile, appVersion, requestedModel);
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) await main();
