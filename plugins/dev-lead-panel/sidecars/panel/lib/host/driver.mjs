/**
 * Host Layer — Ultra-thin Antigravity `HostDriver` reverse probe.
 *
 * Reads Antigravity host environment variables (`ANTIGRAVITY_LS_ADDRESS`,
 * `ANTIGRAVITY_CSRF_TOKEN`, `ANTIGRAVITY_PROJECT_ID`, `ANTIGRAVITY_AGENTAPI_EXE`)
 * locally and NEVER sends any host credentials or LS addresses over UDS or logs.
 *
 * Connects outbound to `<devLeadHome>/dev-lead-runtime.sock` via `runtime-client.mjs`,
 * discovers locally reachable Antigravity sessions via `kernelClient` + `ConversationService`,
 * and executes Center-dispatched `runtime.invoke` (`agentapi`) and `runtime.inspect`
 * (`ConversationService/GetConversation`) requests locally.
 */

import { randomUUID } from 'node:crypto';
import { resolveProjectIdForConversation, sendMessageAsUser } from './agentapi.mjs';
import { getConversationState } from './conversation-service.mjs';
import { createRuntimeClient, DEFAULT_HEARTBEAT_INTERVAL_MS } from './runtime-client.mjs';

const DEFAULT_MAX_CONCURRENCY = 4;
const DEFAULT_SESSION_SYNC_INTERVAL_MS = 30_000;

export function hasAntigravityHostEnv(env = process.env) {
  const lsAddr = String(env?.ANTIGRAVITY_LS_ADDRESS || '').trim();
  const csrf = String(env?.ANTIGRAVITY_CSRF_TOKEN || '').trim();
  return Boolean(lsAddr && csrf);
}

export function shouldStartHostDriver({ enabled, env = process.env } = {}) {
  if (typeof enabled === 'boolean') return enabled;
  const raw = String(env?.DEV_LEAD_HOST_DRIVER ?? '').trim().toLowerCase();
  if (raw === '0' || raw === 'false' || raw === 'off' || raw === 'no') return false;
  if (raw === '1' || raw === 'true' || raw === 'on' || raw === 'yes') return true;
  return hasAntigravityHostEnv(env);
}

export function normalizeRunState(rawState) {
  const upper = String(rawState || '').trim().toUpperCase();
  if (!upper) return 'unknown';
  if (upper === 'RUN_STATE_IDLE' || upper === 'IDLE') return 'idle';
  if (
    upper === 'RUN_STATE_RUNNING' ||
    upper === 'RUNNING' ||
    upper === 'RUN_STATE_CANCELLING' ||
    upper === 'CANCELLING' ||
    upper === 'RUN_STATE_PENDING' ||
    upper === 'PENDING' ||
    upper === 'RUN_STATE_IN_PROGRESS'
  ) {
    return 'running';
  }
  if (
    upper === 'RUN_STATE_WAITING' ||
    upper === 'WAITING' ||
    upper === 'RUN_STATE_WAITING_FOR_USER' ||
    upper === 'RUN_STATE_AWAITING_USER'
  ) {
    return 'waiting';
  }
  return 'unknown';
}

function isAntigravityHarness(raw) {
  const norm = String(raw || '').trim().toLowerCase();
  return !norm || norm === 'antigravity' || norm === 'agy';
}

function extractProjectIdFromConversationRaw(raw) {
  const candidates = [
    raw?.metadata?.projectId,
    raw?.conversation?.metadata?.projectId,
    raw?.conversationMetadata?.metadata?.projectId,
    raw?.projectId,
  ];
  for (const val of candidates) {
    if (typeof val === 'string') return val.trim();
  }
  return undefined;
}

function buildSecretRedactor(env) {
  const secrets = [
    String(env?.ANTIGRAVITY_CSRF_TOKEN || '').trim(),
    String(env?.ANTIGRAVITY_LS_ADDRESS || '').trim(),
    String(env?.DEV_LEAD_RUNTIME_TOKEN || '').trim(),
  ].filter(Boolean);

  return function redactHostSecrets(text) {
    let out = String(text || '');
    for (const secret of secrets) {
      if (secret.length >= 3) {
        out = out.split(secret).join('[REDACTED]');
      }
    }
    return out;
  };
}

export function createAntigravityHostDriver({
  devLeadHome = '',
  socketPath = '',
  env = process.env,
  kernelClient = null,
  bootId = `boot-${randomUUID().slice(0, 8)}`,
  windowId = '',
  maxConcurrency = DEFAULT_MAX_CONCURRENCY,
  heartbeatIntervalMs = DEFAULT_HEARTBEAT_INTERVAL_MS,
  sessionSyncIntervalMs = DEFAULT_SESSION_SYNC_INTERVAL_MS,
  reconnectInitialMs,
  reconnectMaxMs,
  registerTimeoutMs,
  runtimeToken,
  sendMessageAsUserFn = sendMessageAsUser,
  resolveProjectIdFn = resolveProjectIdForConversation,
  getConversationStateFn = getConversationState,
  getSessionsFn = null,
  onRegistered = null,
  onDisconnected = null,
  onError = null,
} = {}) {
  const redactHostSecrets = buildSecretRedactor(env);
  const localProjectId = String(env?.ANTIGRAVITY_PROJECT_ID || '').trim();
  const initialConvId = String(env?.ANTIGRAVITY_CONVERSATION_ID || '').trim();
  const resolvedWindowId =
    String(windowId || env?.ANTIGRAVITY_WINDOW_ID || '').trim() || `window-${process.pid}`;
  const resolvedRuntimeToken = String(runtimeToken ?? env?.DEV_LEAD_RUNTIME_TOKEN ?? '').trim();

  const knownSessions = new Map();
  if (initialConvId) {
    knownSessions.set(initialConvId, {
      sessionId: initialConvId,
      projectId: localProjectId,
      projectIdResolved: Boolean(localProjectId),
      state: 'idle',
    });
  }

  const capabilities = ['session.inspect', 'session.inject', 'reply.explicit'];

  function buildRuntimeInfo() {
    const projectIds = new Set();
    if (localProjectId) projectIds.add(localProjectId);
    for (const entry of knownSessions.values()) {
      if (entry.projectId) projectIds.add(entry.projectId);
    }
    return {
      harness: 'antigravity',
      bootId: String(bootId),
      windowId: resolvedWindowId,
      pid: process.pid,
      projectIds: [...projectIds],
      capabilities: [...capabilities],
      maxConcurrency: Math.max(1, Number(maxConcurrency) || DEFAULT_MAX_CONCURRENCY),
    };
  }

  let sessionSyncTimer = null;
  let stopped = false;
  let syncInFlight = false;
  let syncPending = false;

  async function discoverKernelCandidateSessionIds() {
    if (!kernelClient) return [];
    let instances = [];
    try {
      if (typeof kernelClient.getOverviewSnapshot === 'function') {
        const snap = await kernelClient.getOverviewSnapshot({ scope: 'all' });
        if (Array.isArray(snap?.instances)) instances = snap.instances;
      } else if (typeof kernelClient.listInstances === 'function') {
        const res = await kernelClient.listInstances();
        if (Array.isArray(res?.instances)) instances = res.instances;
      }
    } catch {
      return [];
    }
    const ids = [];
    for (const inst of instances) {
      if (!inst || typeof inst !== 'object') continue;
      if (!isAntigravityHarness(inst.harness ?? inst.owner_harness)) continue;
      const sid = String(inst.owner || inst.owner_session || '').trim();
      if (sid) ids.push(sid);
    }
    return ids;
  }

  async function resolveAndCacheProjectId(sessionId, convRaw) {
    const fromRaw = extractProjectIdFromConversationRaw(convRaw);
    if (fromRaw !== undefined) return fromRaw;
    const existing = knownSessions.get(sessionId);
    if (existing?.projectIdResolved) return existing.projectId || '';
    if (sessionId === initialConvId && localProjectId) return localProjectId;
    try {
      const lookedUp = await resolveProjectIdFn(sessionId, { env });
      if (typeof lookedUp === 'string') return lookedUp.trim();
    } catch {
      // Metadata lookup is best-effort during discovery.
    }
    return existing?.projectId || '';
  }

  async function collectSessions() {
    if (typeof getSessionsFn === 'function') {
      const custom = await getSessionsFn();
      return Array.isArray(custom) ? custom : [];
    }

    const candidateIds = new Set(knownSessions.keys());
    if (initialConvId) candidateIds.add(initialConvId);
    for (const sid of await discoverKernelCandidateSessionIds()) {
      candidateIds.add(sid);
    }

    const items = [];
    for (const sessionId of candidateIds) {
      const existing = knownSessions.get(sessionId);
      let convRes = null;
      try {
        convRes = await getConversationStateFn(sessionId, { env });
      } catch {
        convRes = null;
      }

      if (convRes?.ok) {
        const state = normalizeRunState(convRes.runState);
        const projectId = await resolveAndCacheProjectId(sessionId, convRes.raw);
        knownSessions.set(sessionId, {
          sessionId,
          projectId,
          projectIdResolved: true,
          state,
        });
        items.push({ sessionId, projectId, state });
      } else if (sessionId === initialConvId && !convRes?.statusCode) {
        // Keep the window's own env conversation when LS is transiently unreachable.
        items.push({
          sessionId,
          projectId: existing?.projectId || localProjectId,
          state: existing?.state || 'unknown',
        });
      }
    }
    return items;
  }

  async function syncSessions() {
    if (stopped || !client.getState().registered) return false;
    if (syncInFlight) {
      syncPending = true;
      return false;
    }
    syncInFlight = true;
    let sent = false;
    try {
      do {
        syncPending = false;
        if (stopped || !client.getState().registered) break;
        const sessions = await collectSessions();
        if (!stopped && client.getState().registered) {
          sent = client.reportSessions(sessions);
        }
      } while (syncPending && !stopped);
      return sent;
    } catch (err) {
      if (typeof onError === 'function') {
        try { onError(new Error(redactHostSecrets(err?.message || 'session sync failed'))); } catch { /* ignore */ }
      }
      return false;
    } finally {
      syncInFlight = false;
    }
  }

  function clearSessionSyncTimer() {
    if (sessionSyncTimer) {
      clearInterval(sessionSyncTimer);
      sessionSyncTimer = null;
    }
  }

  function startSessionSyncLoop() {
    clearSessionSyncTimer();
    const interval = Number(sessionSyncIntervalMs);
    if (!Number.isFinite(interval) || interval <= 0) return;
    sessionSyncTimer = setInterval(() => {
      if (!stopped) void syncSessions();
    }, Math.max(100, Math.round(interval)));
    if (typeof sessionSyncTimer.unref === 'function') sessionSyncTimer.unref();
  }

  async function handleInvoke(frame) {
    const sessionId = String(frame?.sessionId || '').trim();
    const prompt = String(frame?.prompt || '').trim();
    if (!sessionId || !prompt) {
      return { ok: false, accepted: false, error: 'Missing sessionId or prompt' };
    }

    // Resolve the target conversation's real projectId whenever not explicitly specified.
    // Falls back to explicit empty string "" when unresolved/project-less so agentapi
    // clears inherited ANTIGRAVITY_PROJECT_ID instead of risking cross-project PermissionDenied.
    const explicitProjectId = typeof frame?.projectId === 'string' ? frame.projectId.trim() : '';
    let effectiveProjectId = explicitProjectId;
    let lookedUp;
    if (!effectiveProjectId) {
      try {
        lookedUp = await resolveProjectIdFn(sessionId, { env, timeoutMs: frame?.timeoutMs });
      } catch {
        lookedUp = undefined;
      }
      effectiveProjectId = typeof lookedUp === 'string' && lookedUp.trim() ? lookedUp.trim() : '';
    }

    try {
      const res = await sendMessageAsUserFn(sessionId, prompt, {
        projectId: effectiveProjectId,
        model: typeof frame?.model === 'string' ? frame.model : '',
        timeoutMs: frame?.timeoutMs,
        env,
      });
      const existing = knownSessions.get(sessionId);
      const resolvedPid =
        (typeof res?.projectId === 'string' && res.projectId.trim()) ||
        effectiveProjectId ||
        (lookedUp === '' ? '' : existing?.projectId || '');
      knownSessions.set(sessionId, {
        sessionId,
        projectId: resolvedPid,
        projectIdResolved: Boolean(explicitProjectId || lookedUp !== undefined || existing?.projectIdResolved),
        state: 'running',
      });
      return { ok: true, accepted: true, error: '' };
    } catch (err) {
      return {
        ok: false,
        accepted: false,
        error: redactHostSecrets(err?.message || 'agentapi invocation failed'),
      };
    }
  }

  async function handleInspect(frame) {
    const sessionId = String(frame?.sessionId || '').trim();
    if (!sessionId) {
      return { ok: false, state: 'unknown', error: 'Missing sessionId' };
    }
    try {
      const res = await getConversationStateFn(sessionId, { env, timeoutMs: frame?.timeoutMs });
      if (!res?.ok) {
        return {
          ok: false,
          state: 'unknown',
          error: redactHostSecrets(res?.error || 'ConversationService inspect failed'),
        };
      }
      const state = normalizeRunState(res.runState);
      const existing = knownSessions.get(sessionId);
      const fromRaw = extractProjectIdFromConversationRaw(res.raw);
      knownSessions.set(sessionId, {
        sessionId,
        projectId: fromRaw !== undefined ? fromRaw : (existing?.projectId || ''),
        projectIdResolved: Boolean(fromRaw !== undefined || existing?.projectIdResolved),
        state,
      });
      return { ok: true, state };
    } catch (err) {
      return {
        ok: false,
        state: 'unknown',
        error: redactHostSecrets(err?.message || 'ConversationService inspect failed'),
      };
    }
  }

  const client = createRuntimeClient({
    devLeadHome,
    socketPath,
    runtimeInfo: buildRuntimeInfo,
    token: resolvedRuntimeToken,
    onInvoke: handleInvoke,
    onInspect: handleInspect,
    redactFn: redactHostSecrets,
    heartbeatIntervalMs,
    reconnectInitialMs,
    reconnectMaxMs,
    registerTimeoutMs,
    onRegistered: (reg) => {
      startSessionSyncLoop();
      void syncSessions();
      if (typeof onRegistered === 'function') onRegistered(reg);
    },
    onDisconnected: () => {
      clearSessionSyncTimer();
      if (typeof onDisconnected === 'function') onDisconnected();
    },
    onError,
  });

  function start() {
    stopped = false;
    client.start();
  }

  async function stop() {
    stopped = true;
    clearSessionSyncTimer();
    await client.stop();
  }

  return {
    start,
    stop,
    close: stop,
    syncSessions,
    getState: () => client.getState(),
    hasActiveInvocations: () => client.hasActiveInvocations(),
  };
}
