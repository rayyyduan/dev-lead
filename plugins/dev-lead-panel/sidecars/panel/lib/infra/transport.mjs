/**
 * Infrastructure Layer — Declarative Async Multi-Harness Transport (`transport.mjs`).
 *
 * Reads per-harness `transportSpec` declaratively from plugin manifests
 * (`plugins/builtin/harness-<id>/dev-lead-plugin.json`, `$DEV_LEAD_HOME/plugins/`)
 * or kernel snapshot `harnesses` metadata — zero hardcoded client dispatchers:
 *   - mode `agentapi`     : direct `agentapi send-message` with automatic SQLite `inbox` fallback
 *   - mode `inbox_queued` : atomic SQLite `inbox` write via `kernel-client.mjs` + optional
 *                           detached non-blocking CLI wakeup driven by manifest `wakeupArgs`
 *
 * Zero external dependencies — Node.js standard library ESM only.
 */

import { spawn } from 'node:child_process';
import { existsSync, readdirSync, readFileSync, statSync } from 'node:fs';
import { dirname, join, resolve as resolvePath } from 'node:path';
import { fileURLToPath } from 'node:url';
import { execAgentApi, resolveProjectIdForConversation } from '../host/agentapi.mjs';
import { createKernelClient } from './kernel-client.mjs';
import { isValidInstanceName, normalizeHarness } from './runtime-utils.mjs';

const MODULE_DIR = dirname(fileURLToPath(import.meta.url));
const MANIFEST_FILENAME = 'dev-lead-plugin.json';
const DEFAULT_HARNESS_ID = 'antigravity';
const SAFE_SESSION_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$/;
const DEFAULT_WAKEUP_PROMPT = '请检查并处理 dev-lead 面板已写入 SQLite inbox 的新拍板。';

const DEFAULT_AGENTAPI_SPEC = Object.freeze({
  mode: 'agentapi',
  defaultDelivery: 'agentapi',
  fallbackMode: 'inbox_queued',
  fallbackDisableEnv: 'DEV_LEAD_INBOX_FALLBACK',
  requiresConversationId: true,
});

function isTruthyEnv(raw) {
  if (typeof raw !== 'string') return false;
  const v = raw.trim().toLowerCase();
  return v === '1' || v === 'true';
}

function isFalsyEnv(raw) {
  if (typeof raw !== 'string') return false;
  const v = raw.trim().toLowerCase();
  return v === '0' || v === 'false';
}

function isSafeSessionId(id) {
  return typeof id === 'string' && !id.includes('..') && SAFE_SESSION_ID_RE.test(id);
}

function readJsonFileSafe(filePath) {
  if (!filePath || !existsSync(filePath)) return null;
  try {
    const parsed = JSON.parse(readFileSync(filePath, 'utf-8'));
    return parsed && typeof parsed === 'object' ? parsed : null;
  } catch {
    return null;
  }
}

function parseExtraWakeupArgs(raw) {
  if (typeof raw !== 'string' || !raw.trim()) return [];
  const trimmed = raw.trim();
  if (trimmed.startsWith('[')) {
    try {
      const parsed = JSON.parse(trimmed);
      if (Array.isArray(parsed)) return parsed.map((v) => String(v || '').trim()).filter(Boolean);
    } catch {
      // Fall through to whitespace tokenization.
    }
  }
  return trimmed.split(/\s+/).filter(Boolean);
}

function normalizeTransportSpec(rawSpec) {
  const src = rawSpec && typeof rawSpec === 'object' ? rawSpec : {};
  const mode = String(src.mode || 'inbox_queued').trim().toLowerCase() || 'inbox_queued';
  const defaultDelivery =
    String(src.defaultDelivery || (mode === 'agentapi' ? 'agentapi' : 'inbox_queued')).trim() || 'inbox_queued';
  const requiresConversationId =
    typeof src.requiresConversationId === 'boolean' ? src.requiresConversationId : mode === 'agentapi';
  return {
    mode,
    defaultDelivery,
    requiresConversationId,
    fallbackMode: src.fallbackMode ? String(src.fallbackMode).trim().toLowerCase() : '',
    fallbackDisableEnv: src.fallbackDisableEnv ? String(src.fallbackDisableEnv).trim() : '',
    envFlag: src.envFlag ? String(src.envFlag).trim() : '',
    binEnv: src.binEnv ? String(src.binEnv).trim() : '',
    extraArgsEnv: src.extraArgsEnv ? String(src.extraArgsEnv).trim() : '',
    defaultCmd: src.defaultCmd ? String(src.defaultCmd).trim() : '',
    wakeupArgs: Array.isArray(src.wakeupArgs) ? src.wakeupArgs.map((a) => String(a)) : [],
    wakeupPrompt: src.wakeupPrompt ? String(src.wakeupPrompt) : '',
  };
}

function scanManifestDir(baseDir, { layer, builtinIds, builtinHarnesses, out }) {
  if (!baseDir || !existsSync(baseDir)) return;
  let entries;
  try {
    entries = readdirSync(baseDir, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name));
  } catch {
    return;
  }
  for (const entry of entries) {
    if (!entry.isDirectory() || entry.name.startsWith('.')) continue;
    const raw = readJsonFileSafe(join(baseDir, entry.name, MANIFEST_FILENAME));
    if (!raw || typeof raw.id !== 'string' || !raw.id.trim()) continue;
    const pluginId = raw.id.trim();
    if (layer !== 'builtin' && (pluginId.startsWith('builtin.') || builtinIds.has(pluginId))) continue;
    const rawHarnesses = raw.contributes?.harnesses;
    const items = Array.isArray(rawHarnesses)
      ? rawHarnesses
      : rawHarnesses && typeof rawHarnesses === 'object'
        ? [rawHarnesses]
        : [];
    for (const item of items) {
      if (!item || typeof item !== 'object') continue;
      const harnessId = String(item.harnessId || item.id || '').trim().toLowerCase();
      if (!harnessId) continue;
      if (layer !== 'builtin' && builtinHarnesses.has(harnessId)) continue;
      if (out[harnessId]) continue;
      if (layer === 'builtin') {
        builtinIds.add(pluginId);
        builtinHarnesses.add(harnessId);
      }
      const aliases = Array.isArray(item.aliases)
        ? item.aliases.map((a) => String(a || '').trim().toLowerCase()).filter(Boolean)
        : [];
      out[harnessId] = {
        harnessId,
        aliases,
        badge: item.badge && typeof item.badge === 'object' ? { ...item.badge } : {},
        transportSpec: normalizeTransportSpec(item.transportSpec),
      };
    }
  }
}

export function loadHarnessSpecsFromDisk({ devLeadHome = '', repoRoot = '', env = process.env } = {}) {
  const metaRepo = devLeadHome ? readJsonFileSafe(join(devLeadHome, '.install-meta.json'))?.repoDir : '';
  const builtinCandidates = [
    repoRoot ? join(repoRoot, 'plugins', 'builtin') : '',
    env?.DEV_LEAD_REPO_DIR ? join(String(env.DEV_LEAD_REPO_DIR).trim(), 'plugins', 'builtin') : '',
    resolvePath(MODULE_DIR, '../../../../../..', 'plugins', 'builtin'),
    typeof metaRepo === 'string' && metaRepo.trim() ? join(metaRepo.trim(), 'plugins', 'builtin') : '',
  ].filter(Boolean);

  const out = {};
  const builtinIds = new Set();
  const builtinHarnesses = new Set();
  for (const dir of builtinCandidates) {
    if (existsSync(dir)) {
      scanManifestDir(dir, { layer: 'builtin', builtinIds, builtinHarnesses, out });
      if (Object.keys(out).length > 0) break;
    }
  }
  if (devLeadHome) {
    scanManifestDir(join(devLeadHome, 'plugins'), { layer: 'user', builtinIds, builtinHarnesses, out });
  }
  if (!out[DEFAULT_HARNESS_ID]) {
    out[DEFAULT_HARNESS_ID] = {
      harnessId: DEFAULT_HARNESS_ID,
      aliases: ['agy'],
      badge: { id: DEFAULT_HARNESS_ID, label: '', tone: 'neutral', show: false },
      transportSpec: normalizeTransportSpec(DEFAULT_AGENTAPI_SPEC),
    };
  }
  return out;
}

/**
 * Fire-and-forget detached CLI wakeup: never blocks HTTP responses, never kills
 * live CLI processes on timeout, and sends only a lightweight nudge so the hook
 * consumes the single authoritative decision from SQLite `inbox` without duplicates.
 */
export function spawnDetachedWakeup(bin, args, { env = process.env, cwd = '' } = {}) {
  const spawnOpts = { env, detached: true, stdio: 'ignore', windowsHide: true };
  if (cwd && typeof cwd === 'string') {
    try {
      if (existsSync(cwd) && statSync(cwd).isDirectory()) spawnOpts.cwd = cwd;
    } catch {
      // Inherit default cwd if configured cwd is unavailable.
    }
  }
  let targetBin = bin;
  let targetArgs = args;
  if (process.platform === 'win32' && /\.(?:cmd|bat)$/i.test(bin)) {
    targetBin = env?.ComSpec || env?.COMSPEC || 'cmd.exe';
    targetArgs = ['/d', '/c', bin, ...args];
  }
  try {
    const child = spawn(targetBin, targetArgs, spawnOpts);
    child.on('error', () => {
      // Decision is already durably stored in SQLite inbox; swallow wakeup spawn errors.
    });
    child.unref();
    return { spawned: true, pid: child.pid ?? null, command: bin, args };
  } catch {
    return { spawned: false, pid: null, command: bin, args };
  }
}

async function enqueueIntoSqliteInbox(ctx, { harness, projectId = null, fallback = false, fallbackReason = '' }) {
  const {
    devLeadHome = '', leadName = '', conversationId = '', message = '', decisionId = '',
    title = '', selectedOption = '', note = '', requestId = '', expectedVersion = null,
    undoWindowMs = null, resolve = true, kernelClient = null, env = process.env,
  } = ctx;

  if (!devLeadHome || !isValidInstanceName(leadName)) {
    throw Object.assign(new Error('Missing or invalid leadName for inbox delivery'), { statusCode: 400 });
  }

  const client = kernelClient || createKernelClient({ devLeadHome, env });
  const kernelRes = await client.enqueueInbox({
    lead: leadName, decisionId, title, option: selectedOption, note, message,
    owner: conversationId, harness, delivery: 'inbox_queued',
    requestId, expectedVersion, undoWindowMs, resolve,
  });

  const result = {
    queued: true,
    inboxId: kernelRes?.inboxId || null,
    key: kernelRes?.key || null,
    deliveryId: kernelRes?.deliveryId || null,
    requestId: kernelRes?.requestId || requestId || null,
    version: kernelRes?.version ?? null,
    status: kernelRes?.status || null,
    deliveryState: kernelRes?.deliveryState || 'queued',
    undoUntilMs: kernelRes?.undoUntilMs ?? null,
    task: kernelRes?.task || null,
    idempotent: Boolean(kernelRes?.idempotent),
  };
  if (fallback) {
    result.fallback = true;
    result.fallbackReason = fallbackReason || 'direct transport unavailable';
  }
  return { harness, delivery: 'inbox_queued', projectId: projectId || null, persistedByKernel: true, result };
}

async function dispatchAgentApiMode(ctx, harness, spec) {
  const {
    devLeadHome = '', leadName = '', conversationId = '', message = '', title = '',
    asUser = true, model = '', projectId: requestedProjectId = '', env = process.env,
    execAgentApiFn = execAgentApi, resolveProjectIdFn = resolveProjectIdForConversation,
  } = ctx;

  const projectId =
    (typeof requestedProjectId === 'string' && requestedProjectId.trim()) ||
    (await resolveProjectIdFn(conversationId));

  const args = ['send-message'];
  if (asUser) {
    args.push('--as-user');
    if (model) args.push(`--model=${model}`);
  } else if (title) {
    args.push(`--title=${title}`);
  }
  args.push(conversationId, message);

  try {
    const result = await execAgentApiFn(args, { projectId });
    return { harness, delivery: spec.defaultDelivery || 'agentapi', projectId: projectId || null, persistedByKernel: false, result };
  } catch (err) {
    const disableFlag = spec.fallbackDisableEnv || 'DEV_LEAD_INBOX_FALLBACK';
    const allowFallback = spec.fallbackMode !== 'none' && !isFalsyEnv(env?.[disableFlag]);
    if (allowFallback && devLeadHome && isValidInstanceName(leadName)) {
      return enqueueIntoSqliteInbox(ctx, {
        harness, projectId: projectId || null, fallback: true,
        fallbackReason: err.message || 'agentapi unavailable',
      });
    }
    throw err;
  }
}

async function dispatchInboxQueuedMode(ctx, harness, spec) {
  const { devLeadHome = '', conversationId = '', cwd = '', env = process.env, spawnWakeupFn = spawnDetachedWakeup } = ctx;
  const queued = await enqueueIntoSqliteInbox(ctx, { harness });

  if (spec.envFlag && isTruthyEnv(env?.[spec.envFlag]) && isSafeSessionId(conversationId)) {
    const bin = ((spec.binEnv && env?.[spec.binEnv]) || spec.defaultCmd || harness).trim() || harness;
    const nudge = spec.wakeupPrompt || DEFAULT_WAKEUP_PROMPT;
    const extraArgs = spec.extraArgsEnv ? parseExtraWakeupArgs(env?.[spec.extraArgsEnv]) : [];
    const wakeArgs = [];
    let splicedExtra = false;
    for (const tok of spec.wakeupArgs || []) {
      if (tok === '{extraArgs}') {
        wakeArgs.push(...extraArgs);
        splicedExtra = true;
      } else {
        wakeArgs.push(tok.replaceAll('{sessionId}', conversationId).replaceAll('{nudge}', nudge));
      }
    }
    if (!splicedExtra && extraArgs.length > 0) wakeArgs.push(...extraArgs);
    const wakeEnv = devLeadHome ? { ...env, DEV_LEAD_HOME: devLeadHome } : env;
    const wakeup = spawnWakeupFn(bin, wakeArgs, { env: wakeEnv, cwd });
    queued.result.wakeupSpawned = Boolean(wakeup?.spawned);
    queued.result.wakeupCommand = bin;
  }
  return queued;
}

export function buildTransportEntry(harnessId, rawSpec) {
  const harness = String(harnessId || DEFAULT_HARNESS_ID).trim().toLowerCase() || DEFAULT_HARNESS_ID;
  const spec = normalizeTransportSpec(rawSpec);
  const dispatch =
    spec.mode === 'agentapi'
      ? (ctx) => dispatchAgentApiMode(ctx, harness, spec)
      : (ctx) => dispatchInboxQueuedMode(ctx, harness, spec);
  return Object.freeze({ harness, defaultDelivery: spec.defaultDelivery, transportSpec: Object.freeze(spec), dispatch });
}

function mergeExternalSpecs(baseSpecs, externalSpecs) {
  const merged = { ...baseSpecs };
  if (!externalSpecs || typeof externalSpecs !== 'object') return merged;
  const list = Array.isArray(externalSpecs) ? externalSpecs : Object.entries(externalSpecs).map(([k, v]) => ({ harnessId: k, ...v }));
  for (const item of list) {
    if (!item || typeof item !== 'object') continue;
    const hid = String(item.harnessId || item.id || '').trim().toLowerCase();
    if (!hid) continue;
    const aliases = Array.isArray(item.aliases)
      ? item.aliases.map((a) => String(a || '').trim().toLowerCase()).filter(Boolean)
      : [];
    merged[hid] = {
      harnessId: hid,
      aliases,
      badge: item.badge && typeof item.badge === 'object' ? { ...item.badge } : {},
      transportSpec: normalizeTransportSpec(item.transportSpec || item),
    };
  }
  return merged;
}

const BUILTIN_SPECS = loadHarnessSpecsFromDisk();
const _registryObj = {};
for (const [hid, meta] of Object.entries(BUILTIN_SPECS)) {
  _registryObj[hid] = buildTransportEntry(hid, meta.transportSpec);
}

export const TRANSPORT_REGISTRY = Object.freeze(_registryObj);
export const SUPPORTED_HARNESSES = Object.freeze(Object.keys(TRANSPORT_REGISTRY));

export function normalizeHarnessId(
  raw,
  { harnessSpecs = null, devLeadHome = '', env = process.env, fallback = DEFAULT_HARNESS_ID } = {},
) {
  const key = normalizeHarness(raw, '');
  if (!key) return fallback;
  let specs = devLeadHome ? loadHarnessSpecsFromDisk({ devLeadHome, env }) : BUILTIN_SPECS;
  if (harnessSpecs) specs = mergeExternalSpecs(specs, harnessSpecs);
  if (specs[key]) return specs[key].harnessId;
  for (const meta of Object.values(specs)) {
    if (Array.isArray(meta.aliases) && meta.aliases.includes(key)) {
      return meta.harnessId;
    }
  }
  return key;
}

export function resolveTransport(harness, { harnessSpecs = null, devLeadHome = '', env = process.env, transportSpec = null } = {}) {
  const key = String(harness ?? '').trim().toLowerCase();
  if (key && transportSpec && typeof transportSpec === 'object') {
    return buildTransportEntry(key, transportSpec);
  }

  let specs = devLeadHome ? loadHarnessSpecsFromDisk({ devLeadHome, env }) : BUILTIN_SPECS;
  if (harnessSpecs) specs = mergeExternalSpecs(specs, harnessSpecs);

  if (key) {
    if (specs[key]) return buildTransportEntry(key, specs[key].transportSpec);
    for (const meta of Object.values(specs)) {
      if (Array.isArray(meta.aliases) && meta.aliases.includes(key)) {
        return buildTransportEntry(meta.harnessId, meta.transportSpec);
      }
    }
  }

  return TRANSPORT_REGISTRY[DEFAULT_HARNESS_ID] || buildTransportEntry(DEFAULT_HARNESS_ID, DEFAULT_AGENTAPI_SPEC);
}

export async function dispatchDecision({
  devLeadHome = '',
  leadName = '',
  conversationId = '',
  harness = DEFAULT_HARNESS_ID,
  message = '',
  decisionId = '',
  title = '',
  selectedOption = '',
  note = '',
  requestId = '',
  expectedVersion = null,
  undoWindowMs = null,
  resolve = true,
  asUser = true,
  model = '',
  projectId = '',
  cwd = '',
  env = process.env,
  kernelClient = null,
  harnessSpecs = null,
  transportSpec = null,
  execAgentApiFn = execAgentApi,
  resolveProjectIdFn = resolveProjectIdForConversation,
  spawnWakeupFn = spawnDetachedWakeup,
} = {}) {
  const finalMessage = String(message || '').trim();
  if (!finalMessage) {
    throw Object.assign(new Error('Decision message must not be empty'), { statusCode: 400 });
  }
  const transport = resolveTransport(harness, { harnessSpecs, devLeadHome, env, transportSpec });
  return transport.dispatch({
    devLeadHome, leadName, conversationId, harness: transport.harness, message: finalMessage,
    decisionId, title, selectedOption, note, requestId, expectedVersion, undoWindowMs, resolve,
    asUser, model, projectId, cwd, env, kernelClient,
    execAgentApiFn, resolveProjectIdFn, spawnWakeupFn,
  });
}
