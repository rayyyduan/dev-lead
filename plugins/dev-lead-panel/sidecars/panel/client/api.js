/**
 * Frontend Transport Layer — Auth token handling, standalone URL scrubbing,
 * JSON API calls (with keepalive flush support), and SSE auto-reconnection.
 */

export const DEFAULT_FETCH_TIMEOUT_MS = 12_000;
export const DEFAULT_HEALTH_TIMEOUT_MS = 5_000;

function createHttpError(res, data = {}) {
  const err = new Error(data?.error || `HTTP ${res.status}`);
  err.status = res.status;
  if (data?.errorCode) err.errorCode = data.errorCode;
  return err;
}

function createTimeoutError(timeoutMs) {
  const secs = Math.max(1, Math.round(timeoutMs / 1000));
  const err = new Error(`请求超时（${secs}s），请重试或刷新面板`);
  err.code = 'ETIMEDOUT';
  err.isTimeout = true;
  return err;
}

export function detectIsInHost() {
  try {
    return Boolean(window.parent && window.parent !== window);
  } catch {
    return true;
  }
}

function extractTokenFromPanelUrl(panelUrl) {
  if (!panelUrl) return '';
  try {
    return new URL(panelUrl).searchParams.get('token') || '';
  } catch {
    return '';
  }
}

export function createPanelApi({
  isInHost,
  fetchTimeoutMs = DEFAULT_FETCH_TIMEOUT_MS,
  fetchImpl = null,
  windowRef = null,
  eventSourceCtor = null,
} = {}) {
  const win = windowRef || (typeof window !== 'undefined' ? window : {});
  const nativeFetch = fetchImpl || globalThis.fetch;
  const EventSourceImpl = eventSourceCtor || globalThis.EventSource;
  const rawSearch =
    (typeof win.__ANTIGRAVITY_SIDECAR_SEARCH__ === 'string' && win.__ANTIGRAVITY_SIDECAR_SEARCH__) ||
    win.location?.search ||
    '';
  const urlParams = new URLSearchParams(
    rawSearch.startsWith('?') ? rawSearch : rawSearch ? `?${rawSearch}` : '',
  );
  const injectedConfig =
    typeof win.__ANTIGRAVITY_SIDECAR_CONFIG__ === 'object' && win.__ANTIGRAVITY_SIDECAR_CONFIG__
      ? win.__ANTIGRAVITY_SIDECAR_CONFIG__
      : null;

  let authToken =
    (injectedConfig && typeof injectedConfig.token === 'string' ? injectedConfig.token : '') ||
    (win.sidecar && typeof win.sidecar.token === 'string' ? win.sidecar.token : '') ||
    urlParams.get('token') ||
    '';

  // Defense-in-depth: strip ?token= from standalone browser address bar after cookie handoff.
  if (!isInHost && win.location?.search && new URLSearchParams(win.location.search).has('token')) {
    try {
      const cleaned = new URL(win.location.href);
      cleaned.searchParams.delete('token');
      win.history?.replaceState?.(null, '', `${cleaned.pathname}${cleaned.search}${cleaned.hash}`);
    } catch {
      // Ignore restricted history APIs.
    }
  }

  function getConversationId() {
    return (win.sidecar && win.sidecar.conversationId) || urlParams.get('conversationId') || '';
  }

  function adoptPanelUrlToken(panelUrl) {
    if (!authToken && panelUrl) {
      authToken = extractTokenFromPanelUrl(panelUrl);
    }
  }

  async function tryRefreshCredentials() {
    const refreshFn = win.sidecar?.auth?.requestCredentialRefresh;
    if (typeof refreshFn !== 'function') return false;
    try {
      const result = await refreshFn();
      const nextTok =
        (typeof result === 'string' && result) ||
        (result && typeof result.token === 'string' && result.token) ||
        (win.sidecar && typeof win.sidecar.token === 'string' && win.sidecar.token) ||
        '';
      if (nextTok && nextTok !== authToken) {
        authToken = nextTok;
      }
      return true;
    } catch {
      return false;
    }
  }

  function runRawFetch(url, opts) {
    // Keepalive requests must use native fetch directly so browser preserves them across pagehide.
    if (!opts.keepalive && win.sidecar && typeof win.sidecar.fetch === 'function') {
      return win.sidecar.fetch(url, opts);
    }
    const headers = new Headers(opts.headers || {});
    if (authToken) headers.set('X-Sidecar-Token', authToken);
    if (opts.body && !headers.has('Content-Type')) {
      headers.set('Content-Type', 'application/json');
    }
    return nativeFetch(url, { credentials: 'same-origin', ...opts, headers });
  }

  function fetchWithTimeout(runFn, { timeoutMs, externalSignal = null, keepalive = false } = {}) {
    if (keepalive || !(timeoutMs > 0) || typeof AbortController !== 'function') {
      return runFn(externalSignal);
    }
    const controller = new AbortController();
    let timedOut = false;
    let timer = null;
    const onExternalAbort = () => controller.abort(externalSignal?.reason);
    if (externalSignal) {
      if (externalSignal.aborted) controller.abort(externalSignal.reason);
      else externalSignal.addEventListener('abort', onExternalAbort, { once: true });
    }
    const cleanup = () => {
      if (timer !== null) {
        clearTimeout(timer);
        timer = null;
      }
      if (externalSignal) externalSignal.removeEventListener('abort', onExternalAbort);
    };
    const fetchPromise = Promise.resolve().then(() => runFn(controller.signal));
    const timeoutPromise = new Promise((_, reject) => {
      timer = setTimeout(() => {
        timedOut = true;
        controller.abort();
        reject(createTimeoutError(timeoutMs));
      }, timeoutMs);
    });
    return Promise.race([fetchPromise, timeoutPromise]).then(
      (res) => { cleanup(); return res; },
      (err) => {
        cleanup();
        if (timedOut) {
          fetchPromise.catch(() => {});
          throw err?.isTimeout ? err : createTimeoutError(timeoutMs);
        }
        throw err;
      },
    );
  }

  function sidecarFetch(url, opts = {}) {
    const { timeoutMs: optTimeoutMs, signal: externalSignal, ...restOpts } = opts || {};
    const timeoutMs = optTimeoutMs ?? fetchTimeoutMs;
    return fetchWithTimeout(
      (signal) => runRawFetch(url, signal ? { ...restOpts, signal } : restOpts),
      { timeoutMs, externalSignal, keepalive: Boolean(restOpts.keepalive) },
    );
  }

  function buildFileUrl(leadName, rawPath) {
    const q = new URLSearchParams();
    q.set('lead', leadName);
    q.set('path', rawPath);
    // Standalone browser uses HttpOnly cookie auth; keep query token only inside host iframes.
    if (isInHost && authToken) q.set('token', authToken);
    return `/api/file?${q.toString()}`;
  }

  function buildScopeQuery({ scope, selectedLead }) {
    const convId = getConversationId();
    const q = new URLSearchParams();
    if (convId) q.set('conversationId', convId);

    if (scope === 'lead' && selectedLead) {
      q.set('lead', selectedLead);
    } else if (scope === 'current' || scope === 'all') {
      q.set('scope', scope);
    } else if (!isInHost || !convId) {
      q.set('scope', 'all');
    }
    return q;
  }

  async function requestJson(url, { method = 'GET', body, keepalive = false, requireDataOk = true } = {}) {
    const opts = { method };
    if (keepalive) opts.keepalive = true;
    if (body !== undefined) opts.body = JSON.stringify(body);
    const res = await sidecarFetch(url, opts);
    const data = await res.json().catch(() => ({}));
    if (!res.ok || (requireDataOk && !data.ok)) {
      throw createHttpError(res, data);
    }
    return data;
  }

  async function fetchDecisions({ scope, selectedLead }) {
    const q = buildScopeQuery({ scope, selectedLead });
    const data = await requestJson(`/api/decisions?${q.toString()}`);
    adoptPanelUrlToken(data.panelUrl);
    return data;
  }

  async function fetchOverview({ scope, selectedLead }) {
    const q = buildScopeQuery({ scope, selectedLead });
    return requestJson(`/api/overview?${q.toString()}`);
  }

  function makeRequestId() {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
      return `req-${crypto.randomUUID()}`;
    }
    return `req-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
  }

  async function submitDecision(entry, { keepalive = false } = {}) {
    if (!entry.requestId) entry.requestId = makeRequestId();
    const payload = {
      leadName: entry.item.leadName,
      decisionId: entry.item.decisionId,
      title: entry.item.title,
      selectedOption: entry.selectedOption,
      note: entry.note,
      requestId: entry.requestId,
      conversationId: entry.item.owner || getConversationId(),
    };
    if (typeof entry.item.version === 'number' && Number.isInteger(entry.item.version)) {
      payload.expectedVersion = entry.item.version;
    }
    if (typeof entry.undoWindowMs === 'number' && Number.isFinite(entry.undoWindowMs)) {
      payload.undoWindowMs = Math.max(0, Math.round(entry.undoWindowMs));
    }
    return requestJson('/api/decide', { method: 'POST', body: payload, keepalive, requireDataOk: false });
  }

  function undoDecision({ deliveryId = '', leadName = '', decisionId = '', key = '', reason = '' } = {}) {
    return requestJson('/api/decisions/undo', {
      method: 'POST',
      body: { deliveryId, leadName, decisionId, key, reason },
    });
  }

  function snoozeDecision({ leadName, decisionId, key, duration }) {
    return requestJson('/api/snooze', { method: 'POST', body: { leadName, decisionId, key, duration } });
  }

  function unsnoozeDecision(body) {
    return requestJson('/api/unsnooze', { method: 'POST', body });
  }

  function clearPendingAck(body) {
    return requestJson('/api/pending-ack/clear', { method: 'POST', body });
  }

  async function fetchTextFile(fileUrl) {
    const res = await sidecarFetch(fileUrl, { method: 'GET' });
    if (!res.ok) throw createHttpError(res);
    return res.text();
  }

  function fetchUpdateStatus({ force = false } = {}) {
    return requestJson(force ? '/api/update/status?force=1' : '/api/update/status');
  }

  async function applyUpdate({ forceSync = false } = {}) {
    const res = await sidecarFetch('/api/update/apply', {
      method: 'POST',
      body: JSON.stringify(forceSync ? { forceSync: true } : {}),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) {
      const err = createHttpError(res, data);
      err.code = data.status || 'error';
      err.data = data;
      throw err;
    }
    return data;
  }

  function fetchPlugins({ status = '', layer = '' } = {}) {
    const q = new URLSearchParams();
    if (status) q.set('status', status);
    if (layer) q.set('layer', layer);
    const qs = q.toString();
    return requestJson(qs ? `/api/plugins?${qs}` : '/api/plugins');
  }

  function runPluginAction(pluginId, actionId, payload = {}) {
    return requestJson(`/api/plugins/${encodeURIComponent(pluginId)}/action`, {
      method: 'POST',
      body: { action: actionId, payload: payload || {} },
    });
  }

  async function checkHealth({ timeoutMs: optTimeoutMs, signal: externalSignal } = {}) {
    const timeoutMs =
      optTimeoutMs ??
      (fetchTimeoutMs > 0 ? Math.min(fetchTimeoutMs, DEFAULT_HEALTH_TIMEOUT_MS) : DEFAULT_HEALTH_TIMEOUT_MS);
    const res = await fetchWithTimeout(
      (signal) => nativeFetch('/health', signal ? { method: 'GET', cache: 'no-store', signal } : { method: 'GET', cache: 'no-store' }),
      { timeoutMs, externalSignal },
    );
    if (!res.ok) throw createHttpError(res);
    const data = await res.json().catch(() => ({}));
    if (!data.ok) throw new Error('unhealthy');
    return data;
  }

  function createSseController({
    onUpdated,
    onUpdateAvailable,
    onConnected,
    onServerRestart,
    retryDelayMs = 3000,
    healthProbeAfterFailures = 2,
  } = {}) {
    let es = null;
    let retryTimer = null;
    let closed = false;
    let consecutiveErrors = 0;
    let lastPid = null;
    let probingHealth = false;

    function parseJson(raw) {
      try {
        return JSON.parse(raw || '{}');
      } catch {
        return {};
      }
    }

    async function probeHealthOnFailure() {
      if (probingHealth || closed) return;
      probingHealth = true;
      try {
        const health = await checkHealth();
        const nextPid = typeof health?.pid === 'number' ? health.pid : null;
        if (nextPid && lastPid !== null && nextPid !== lastPid) {
          const prevPid = lastPid;
          lastPid = nextPid;
          if (typeof onServerRestart === 'function') {
            onServerRestart({ prevPid, nextPid, source: 'health' });
          }
        }
      } catch {
        // Ignore transient health probe errors during restart.
      } finally {
        probingHealth = false;
      }
    }

    function connect() {
      if (es || closed || typeof EventSourceImpl !== 'function') return;
      const q = new URLSearchParams();
      if (isInHost && authToken) q.set('token', authToken);
      const url = q.toString() ? `/api/events?${q.toString()}` : '/api/events';

      try {
        const nextEs = new EventSourceImpl(url, { withCredentials: true });
        es = nextEs;
        nextEs.addEventListener('connected', (ev) => {
          consecutiveErrors = 0;
          const payload = parseJson(ev?.data);
          const nextPid = typeof payload.pid === 'number' ? payload.pid : null;
          const prevPid = lastPid;
          if (nextPid !== null) lastPid = nextPid;
          if (typeof onConnected === 'function') onConnected(payload);
          if (nextPid !== null && prevPid !== null && nextPid !== prevPid && typeof onServerRestart === 'function') {
            onServerRestart({ prevPid, nextPid, source: 'sse' });
          }
        });
        const handleStateEvent = (ev) => {
          consecutiveErrors = 0;
          if (typeof onUpdated === 'function') onUpdated(parseJson(ev?.data));
        };
        nextEs.addEventListener('state_changed', handleStateEvent);
        nextEs.addEventListener('decisions_updated', handleStateEvent);
        nextEs.addEventListener('update_available', (ev) => {
          if (typeof onUpdateAvailable === 'function') onUpdateAvailable(parseJson(ev?.data));
        });
        nextEs.onerror = () => {
          if (es === nextEs) {
            nextEs.close();
            es = null;
            consecutiveErrors += 1;
            if (consecutiveErrors >= healthProbeAfterFailures) probeHealthOnFailure();
            if (!retryTimer && !closed) {
              retryTimer = setTimeout(() => {
                retryTimer = null;
                connect();
              }, retryDelayMs);
            }
          }
        };
      } catch {
        // EventSource unavailable; periodic sync remains active.
      }
    }

    function close() {
      closed = true;
      if (retryTimer) {
        clearTimeout(retryTimer);
        retryTimer = null;
      }
      if (es) {
        es.close();
        es = null;
      }
    }

    return { connect, close };
  }

  return {
    getConversationId,
    buildFileUrl,
    sidecarFetch,
    tryRefreshCredentials,
    fetchDecisions,
    fetchOverview,
    submitDecision,
    undoDecision,
    snoozeDecision,
    unsnoozeDecision,
    clearPendingAck,
    fetchTextFile,
    fetchUpdateStatus,
    applyUpdate,
    fetchPlugins,
    runPluginAction,
    checkHealth,
    createSseController,
  };
}
