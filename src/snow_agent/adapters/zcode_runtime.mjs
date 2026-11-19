// Use the installed Desktop libraries for account secrets and project-token refresh.
// stdout contains paths and model metadata only; credentials stay in private files.
import fs from 'node:fs/promises';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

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

export function startModels(envelope, now) {
  if (envelope.success === false || ![0, 200].includes(envelope.code ?? 0)) return null;
  const plans = (envelope.data?.plans ?? []).filter(p =>
    p.status?.toLowerCase() === 'active' &&
    (!p.ends_at || Number(p.ends_at) > now) &&
    (!p.plan_id && !p.name || /start[- ]plan/i.test(`${p.plan_id} ${p.name}`)));
  if (!plans.length) return [];
  const ids = new Set();
  for (const balance of envelope.data?.balances ?? []) {
    const associated = plans.filter(p => balance.user_plan_id && p.user_plan_id ?
      p.user_plan_id === balance.user_plan_id : p.plan_id === balance.plan_id);
    if (!associated.length) continue;
    for (const cap of balance.capabilities ?? []) {
      if (cap.toLowerCase().startsWith('model:')) ids.add(cap.slice(6));
    }
    if (!balance.capabilities?.length && balance.show_name) ids.add(balance.show_name);
  }
  return [...ids];
}

async function main() {
  const [resources, directory, pinnedFile, appVersion] = process.argv.slice(2);
  const privateDir = await fs.mkdtemp(path.join(directory, 'zcode-runtime-'));
  await fs.chmod(privateDir, 0o700);
  try {
    const asar = path.join(resources, 'app.asar', 'out');
    const createStore = await nativeExport(path.join(asar, 'main'), 'createCredentialService');
    const Client = await nativeExport(path.join(asar, 'host'), 'ProjectAccessTokenClient');
    const buildHeaders = await nativeExport(path.join(asar, 'host'), 'buildZCodeSourceHeadersFromContext');
    const store = createStore();
    const baseDir = process.env.ZCODE_DATA_BASE_DIR || process.env.HOME;
    const settings = JSON.parse(await fs.readFile(path.join(baseDir, '.zcode/v2/setting.json')));
    const builtin = JSON.parse(await fs.readFile(path.join(resources, 'config/provider/zcode-builtin.json')));
    const personal = JSON.parse(await fs.readFile(path.join(baseDir, '.zcode/v2/provider_config.json')));
    const family = settings.providerFamilyDomain || 'bigmodel';
    const login = await store.load('oauth:active_provider');
    if (login !== family) throw new Error('The selected ZCode account family is not logged in');
    const profile = JSON.parse(await store.load(`oauth:${family}:user_info`));
    const accountId = String(profile.id || profile.user_id || '');
    if (!accountId) throw new Error('The ZCode account identity is unavailable');
    const jwt = await store.load('zcodejwttoken');
    const telemetry = JSON.parse(await fs.readFile(path.join(baseDir, '.zcode/v2/telemetry-state.json')));
    const sourceHeaders = buildHeaders({ appVersion, platform: process.platform, arch: process.arch,
      deviceMid: telemetry.deviceMid, clientLanguage: settings.locale || 'zh-CN',
      clientTimezone: Intl.DateTimeFormat().resolvedOptions().timeZone });
    const request = async (url, init = {}) => {
      const response = await fetch(url, { ...init, headers: { ...sourceHeaders, ...init.headers },
        signal: AbortSignal.timeout(15000) });
      if (!response.ok) throw new Error(`ZCode account request failed (HTTP ${response.status})`);
      return response.json();
    };
    let pinned;
    try { pinned = JSON.parse(await fs.readFile(pinnedFile)); }
    catch (error) { if (error.code !== 'ENOENT') throw error; }
    if (pinned && pinned.family !== family) throw new Error('The task account family changed');
    const defaultSelection = personal.config.defaultModelSelection;
    let selection;
    let key;
    let startStatus = pinned?.start_status || 'not_checked';
    const endpoint = settings.zcodeEndpointOrigin || 'https://zcode.z.ai';
    if (!pinned || pinned.plan === 'start-plan') {
      let models;
      try {
        const envelope = await request(`${endpoint}/api/v1/zcode-plan/billing/balance?app_version=${encodeURIComponent(appVersion)}`,
          { headers: { Authorization: `Bearer ${jwt}` } });
        models = startModels(envelope, envelope.data?.server_time ?? Date.now() / 1000);
        startStatus = models === null ? 'query_failed' : models.length ? 'available' : 'unavailable';
      } catch { startStatus = 'query_failed'; }
      if (models?.length && jwt) {
        const model = pinned?.model || (models.includes('GLM-5.3-Flash') ? 'GLM-5.3-Flash' : models[0]);
        if (models.includes(model)) {
          selection = { family, plan: 'start-plan', source_provider: `account:${family}-start-plan`,
            provider: `snow-${family}-start-plan`, model, reasoning: pinned?.reasoning || 'high' };
          key = jwt;
        }
      }
      if (pinned && !selection) throw new Error('The task Start Plan is no longer available');
    }
    if (!selection) {
      const connection = settings.providerFamilyConnectionSelections?.[family];
      const plan = pinned?.plan || connection?.kind || 'individual-coding-plan';
      if (!['individual-coding-plan', 'team-coding-plan'].includes(plan)) {
        throw new Error('No supported ZCode Coding Plan connection is selected');
      }
      const client = new Client({ locationStore: store, request });
      const material = await client.resolve({ origin: family === 'bigmodel' ? 'https://bigmodel.cn' : 'https://chat.z.ai',
        family, loginToken: await store.load(`oauth:${family}:access_token`), accountId,
        ...(plan === 'team-coding-plan' ? { team: {
          organizationId: connection.organizationId, projectId: connection.projectId } } : {}) });
      if (!material?.token) throw new Error('The ZCode Coding Plan request token is unavailable');
      key = material.token;
      const model = pinned?.model || (defaultSelection?.providerId?.startsWith(`account:${family}-`) ?
        defaultSelection.modelId : 'GLM-5.3-Flash');
      selection = { family, plan, source_provider: `account:${family}-${plan}`,
        provider: `snow-${family}-${plan}`, model,
        reasoning: pinned?.reasoning || defaultSelection?.options?.reasoningLevel || 'high' };
    }
    selection.start_status = startStatus;
    const templateId = family === 'bigmodel' ? 'bigmodel-api' : 'zai-api';
    const template = builtin.config.providerConfigRules.templateRules.find(r => r.templateId === templateId);
    const templateModels = template?.config.builtinModelIds || [];
    if (!templateModels.includes(selection.model)) throw new Error('The task model is not in the native catalog');
    const accountProvider = builtin.config.providerConfigRules.providerRules.find(
      rule => rule.providerId === selection.source_provider);
    if (!accountProvider?.config.api) throw new Error('The account API is absent from the native catalog');
    const modelRules = templateModels.map(modelId => ({ providerId: selection.provider, modelId,
      config: { enabled: modelId === selection.model } }));
    const config = { schemaVersion: 1, config: { providerOrder: [selection.provider],
      providerConfigRules: { providerRules: [{ providerId: selection.provider,
        templateId, providerName: 'Snow ZCode account',
        config: { group: 'standard-personal', personalModelIds: [], modelOrder: [selection.model],
          access: { type: 'api-key', apiKey: key },
          api: accountProvider.config.api } }] },
      modelConfigRules: { providerModelRules: modelRules, manualProviderModelRules: [] },
      defaultModelSelection: { providerId: selection.provider, modelId: selection.model,
        options: { reasoningLevel: selection.reasoning } } } };
    const file = path.join(privateDir, 'provider_config.json');
    await fs.writeFile(file, JSON.stringify(config), { mode: 0o600 });
    await fs.writeFile(pinnedFile, JSON.stringify(selection), { mode: 0o600 });
    console.log(JSON.stringify({ directory: privateDir, personal: file, selection, start_status: startStatus }));
  } catch (error) {
    await fs.rm(privateDir, { recursive: true, force: true });
    // Native failures may contain request material; never print their raw messages.
    console.error('ZCode account preparation failed; verify the desktop login and Coding Plan connection.');
    process.exitCode = 1;
  }
}
if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) await main();
