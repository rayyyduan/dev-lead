/**
 * Infrastructure Layer — Async Non-Blocking Multi-Harness Transport (`transport.mjs`).
 *
 * Delivers panel decisions cleanly without lockless JSONL double-writes or 15s blocking CLI kills:
 *   - antigravity : `agentapi send-message` (automatically degrades into SQLite `inbox` on failure
 *                   unless `DEV_LEAD_INBOX_FALLBACK=0` or `leadName` is absent)
 *   - claude      : atomic SQLite `inbox` write via `kernel-client.mjs` + optional detached non-blocking CLI wakeup
 *   - codex       : atomic SQLite `inbox` write via `kernel-client.mjs` + optional detached non-blocking CLI wakeup
 *   - cursor      : atomic SQLite `inbox` write via `kernel-client.mjs`
 *
 * Zero external dependencies — Node.js standard library ESM only.
 */

import { spawn } from 'node:child_process';
import { existsSync, statSync } from 'node:fs';
import { execAgentApi, resolveProjectIdForConversation } from './agentapi.mjs';
import { createKernelClient } from './kernel-client.mjs';
import { VALID_HARNESSES, isValidInstanceName, normalizeHarness } from './runtime-utils.mjs';

const SAFE_SESSION_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$/;
const DEFAULT_WAKEUP_PROMPT = '请检查并处理 dev-lead 面板已写入 SQLite inbox 的新拍板。';

export const SUPPORTED_HARNESSES = Object.freeze([...VALID_HARNESSES]);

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

/**
 * Fire-and-forget detached CLI wakeup: never blocks HTTP responses, never kills
 * live CLI processes on timeout, and sends only a lightweight nudge so the hook
 * consumes the single authoritative decision from SQLite `inbox` without duplicates.
 */
export function spawnDetachedWakeup(bin, args, { env = process.env, cwd = '' } = {}) {
  const spawnOpts = {
    env,
    detached: true,
    stdio: 'ignore',
  };
  if (cwd && typeof cwd === 'string') {
    try {
      if (existsSync(cwd) && statSync(cwd).isDirectory()) {
        spawnOpts.cwd = cwd;
      }
    } catch {
      // Inherit default cwd if configured cwd is unavailable.
    }
  }

  try {
    const child = spawn(bin, args, spawnOpts);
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
    devLeadHome = '',
    leadName = '',
    conversationId = '',
    message = '',
    decisionId = '',
    title = '',
    selectedOption = '',
    note = '',
    kernelClient = null,
    env = process.env,
  } = ctx;

  if (!devLeadHome || !isValidInstanceName(leadName)) {
    throw Object.assign(new Error('Missing or invalid leadName for inbox delivery'), {
      statusCode: 400,
    });
  }

  const client = kernelClient || createKernelClient({ devLeadHome, env });
  const kernelRes = await client.enqueueInbox({
    lead: leadName,
    decisionId,
    title,
    option: selectedOption,
    note,
    message,
    owner: conversationId,
    harness,
    delivery: 'inbox_queued',
  });

  const result = {
    queued: true,
    inboxId: kernelRes?.inboxId || null,
    key: kernelRes?.key || null,
  };
  if (fallback) {
    result.fallback = true;
    result.fallbackReason = fallbackReason || 'direct transport unavailable';
  }

  return {
    harness,
    delivery: 'inbox_queued',
    projectId: projectId || null,
    persistedByKernel: true,
    result,
  };
}

async function dispatchAntigravity(ctx) {
  const {
    devLeadHome = '',
    leadName = '',
    conversationId = '',
    message = '',
    title = '',
    asUser = true,
    model = '',
    projectId: requestedProjectId = '',
    env = process.env,
    execAgentApiFn = execAgentApi,
    resolveProjectIdFn = resolveProjectIdForConversation,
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
    return {
      harness: 'antigravity',
      delivery: 'agentapi',
      projectId: projectId || null,
      persistedByKernel: false,
      result,
    };
  } catch (err) {
    const allowFallback = !isFalsyEnv(env?.DEV_LEAD_INBOX_FALLBACK);
    if (allowFallback && devLeadHome && isValidInstanceName(leadName)) {
      return enqueueIntoSqliteInbox(ctx, {
        harness: 'antigravity',
        projectId: projectId || null,
        fallback: true,
        fallbackReason: err.message || 'agentapi unavailable',
      });
    }
    throw err;
  }
}

async function dispatchQueuedWithOptionalWakeup(ctx, { harness, flagEnvKey, binEnvKey, defaultBin, buildWakeArgs }) {
  const { conversationId = '', cwd = '', env = process.env, spawnWakeupFn = spawnDetachedWakeup } = ctx;
  const queued = await enqueueIntoSqliteInbox(ctx, { harness });

  if (isTruthyEnv(env?.[flagEnvKey]) && isSafeSessionId(conversationId)) {
    const bin = (env?.[binEnvKey] || defaultBin).trim() || defaultBin;
    const wakeArgs = buildWakeArgs(conversationId, DEFAULT_WAKEUP_PROMPT);
    const wakeup = spawnWakeupFn(bin, wakeArgs, { env, cwd });
    queued.result.wakeupSpawned = Boolean(wakeup?.spawned);
    queued.result.wakeupCommand = bin;
  }

  return queued;
}

function dispatchClaude(ctx) {
  return dispatchQueuedWithOptionalWakeup(ctx, {
    harness: 'claude',
    flagEnvKey: 'DEV_LEAD_CLAUDE_CLI_DISPATCH',
    binEnvKey: 'DEV_LEAD_CLAUDE_BIN',
    defaultBin: 'claude',
    buildWakeArgs: (sid, nudge) => ['--resume', sid, '-p', nudge],
  });
}

function dispatchCodex(ctx) {
  return dispatchQueuedWithOptionalWakeup(ctx, {
    harness: 'codex',
    flagEnvKey: 'DEV_LEAD_CODEX_CLI_DISPATCH',
    binEnvKey: 'DEV_LEAD_CODEX_BIN',
    defaultBin: 'codex',
    buildWakeArgs: (sid, nudge) => ['exec', 'resume', sid, nudge],
  });
}

function dispatchCursor(ctx) {
  return enqueueIntoSqliteInbox(ctx, { harness: 'cursor' });
}

export const TRANSPORT_REGISTRY = Object.freeze({
  antigravity: Object.freeze({ harness: 'antigravity', defaultDelivery: 'agentapi', dispatch: dispatchAntigravity }),
  claude: Object.freeze({ harness: 'claude', defaultDelivery: 'inbox_queued', dispatch: dispatchClaude }),
  codex: Object.freeze({ harness: 'codex', defaultDelivery: 'inbox_queued', dispatch: dispatchCodex }),
  cursor: Object.freeze({ harness: 'cursor', defaultDelivery: 'inbox_queued', dispatch: dispatchCursor }),
});

export function resolveTransport(harness) {
  return TRANSPORT_REGISTRY[normalizeHarness(harness, 'antigravity')];
}

export async function dispatchDecision({
  devLeadHome = '',
  leadName = '',
  conversationId = '',
  harness = 'antigravity',
  message = '',
  decisionId = '',
  title = '',
  selectedOption = '',
  note = '',
  asUser = true,
  model = '',
  projectId = '',
  cwd = '',
  env = process.env,
  kernelClient = null,
  execAgentApiFn = execAgentApi,
  resolveProjectIdFn = resolveProjectIdForConversation,
  spawnWakeupFn = spawnDetachedWakeup,
} = {}) {
  const finalMessage = String(message || '').trim();
  if (!finalMessage) {
    throw Object.assign(new Error('Decision message must not be empty'), { statusCode: 400 });
  }
  const transport = resolveTransport(harness);
  return transport.dispatch({
    devLeadHome,
    leadName,
    conversationId,
    harness: transport.harness,
    message: finalMessage,
    decisionId,
    title,
    selectedOption,
    note,
    asUser,
    model,
    projectId,
    cwd,
    env,
    kernelClient,
    execAgentApiFn,
    resolveProjectIdFn,
    spawnWakeupFn,
  });
}
