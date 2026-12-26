/**
 * Frontend Transport Layer — Auth token handling, standalone URL scrubbing,
 * JSON API calls (with keepalive flush support), and SSE auto-reconnection.
 */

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

export function createPanelApi({ isInHost }) {
  const rawSearch =
    (typeof window.__ANTIGRAVITY_SIDECAR_SEARCH__ === 'string' && window.__ANTIGRAVITY_SIDECAR_SEARCH__) ||
    window.location.search ||
    '';
  const urlParams = new URLSearchParams(
    rawSearch.startsWith('?') ? rawSearch : rawSearch ? `?${rawSearch}` : '',
  );
  const injectedConfig =
    typeof window.__ANTIGRAVITY_SIDECAR_CONFIG__ === 'object' && window.__ANTIGRAVITY_SIDECAR_CONFIG__
      ? window.__ANTIGRAVITY_SIDECAR_CONFIG__
      : null;

  let authToken =
    (injectedConfig && typeof injectedConfig.token === 'string' ? injectedConfig.token : '') ||
    (window.sidecar && typeof window.sidecar.token === 'string' ? window.sidecar.token : '') ||
    urlParams.get('token') ||
    '';

  // Defense-in-depth: strip ?token= from standalone browser address bar after cookie handoff.
  if (!isInHost && window.location.search && new URLSearchParams(window.location.search).has('token')) {
    try {
      const cleaned = new URL(window.location.href);
      cleaned.searchParams.delete('token');
      window.history.replaceState(null, '', `${cleaned.pathname}${cleaned.search}${cleaned.hash}`);
    } catch {
      // Ignore restricted history APIs.
    }
  }

  function getConversationId() {
    return (window.sidecar && window.sidecar.conversationId) || urlParams.get('conversationId') || '';
  }

  function adoptPanelUrlToken(panelUrl) {
    if (!authToken && panelUrl) {
      authToken = extractTokenFromPanelUrl(panelUrl);
    }
  }

  function sidecarFetch(url, opts = {}) {
    // Keepalive requests must use native fetch directly so browser preserves them across pagehide.
    if (!opts.keepalive && window.sidecar && typeof window.sidecar.fetch === 'function') {
      return window.sidecar.fetch(url, opts);
    }
    const headers = new Headers(opts.headers || {});
    if (authToken) headers.set('X-Sidecar-Token', authToken);
    if (opts.body && !headers.has('Content-Type')) {
      headers.set('Content-Type', 'application/json');
    }
    return fetch(url, { credentials: 'same-origin', ...opts, headers });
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

  async function fetchDecisions({ scope, selectedLead }) {
    const q = buildScopeQuery({ scope, selectedLead });
    const res = await sidecarFetch(`/api/decisions?${q.toString()}`, { method: 'GET' });
    const data = await res.json();
    if (!res.ok || !data.ok) {
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    adoptPanelUrlToken(data.panelUrl);
    return data;
  }

  async function fetchOverview({ scope, selectedLead }) {
    const q = buildScopeQuery({ scope, selectedLead });
    const res = await sidecarFetch(`/api/overview?${q.toString()}`, { method: 'GET' });
    const data = await res.json();
    if (!res.ok || !data.ok) {
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    return data;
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
    const res = await sidecarFetch('/api/decide', {
      method: 'POST',
      keepalive,
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const err = new Error(data.error || `HTTP ${res.status}`);
      err.status = res.status;
      err.errorCode = data.errorCode || '';
      throw err;
    }
    return data;
  }

  async function undoDecision({ deliveryId = '', leadName = '', decisionId = '', key = '', reason = '' } = {}) {
    const res = await sidecarFetch('/api/decisions/undo', {
      method: 'POST',
      body: JSON.stringify({ deliveryId, leadName, decisionId, key, reason }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) {
      const err = new Error(data.error || `HTTP ${res.status}`);
      err.status = res.status;
      err.errorCode = data.errorCode || '';
      throw err;
    }
    return data;
  }

  async function snoozeDecision({ leadName, decisionId, key, duration }) {
    const res = await sidecarFetch('/api/snooze', {
      method: 'POST',
      body: JSON.stringify({ leadName, decisionId, key, duration }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) {
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    return data;
  }

  async function unsnoozeDecision(body) {
    const res = await sidecarFetch('/api/unsnooze', {
      method: 'POST',
      body: JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) {
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    return data;
  }

  async function clearPendingAck(body) {
    const res = await sidecarFetch('/api/pending-ack/clear', {
      method: 'POST',
      body: JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) {
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    return data;
  }

  async function fetchTextFile(fileUrl) {
    const res = await sidecarFetch(fileUrl, { method: 'GET' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res.text();
  }

  async function fetchUpdateStatus({ force = false } = {}) {
    const url = force ? '/api/update/status?force=1' : '/api/update/status';
    const res = await sidecarFetch(url, { method: 'GET' });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) {
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    return data;
  }

  async function applyUpdate({ forceSync = false } = {}) {
    const res = await sidecarFetch('/api/update/apply', {
      method: 'POST',
      body: JSON.stringify(forceSync ? { forceSync: true } : {}),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) {
      const err = new Error(data.error || `HTTP ${res.status}`);
      err.status = res.status;
      err.code = data.status || 'error';
      err.data = data;
      throw err;
    }
    return data;
  }

  async function fetchPlugins({ status = '', layer = '' } = {}) {
    const q = new URLSearchParams();
    if (status) q.set('status', status);
    if (layer) q.set('layer', layer);
    const qs = q.toString();
    const res = await sidecarFetch(qs ? `/api/plugins?${qs}` : '/api/plugins', { method: 'GET' });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) {
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    return data;
  }

  async function runPluginAction(pluginId, actionId, payload = {}) {
    const res = await sidecarFetch(`/api/plugins/${encodeURIComponent(pluginId)}/action`, {
      method: 'POST',
      body: JSON.stringify({ action: actionId, payload: payload || {} }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) {
      const err = new Error(data.error || `HTTP ${res.status}`);
      err.status = res.status;
      throw err;
    }
    return data;
  }

  async function checkHealth() {
    const res = await fetch('/health', { method: 'GET', cache: 'no-store' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json().catch(() => ({}));
    if (!data.ok) throw new Error('unhealthy');
    return data;
  }

  function createSseController({ onUpdated, onUpdateAvailable } = {}) {
    let es = null;
    let retryTimer = null;

    function connect() {
      if (es) return;
      const q = new URLSearchParams();
      if (isInHost && authToken) q.set('token', authToken);
      const url = q.toString() ? `/api/events?${q.toString()}` : '/api/events';

      try {
        const nextEs = new EventSource(url, { withCredentials: true });
        es = nextEs;
        const handleStateEvent = (ev) => {
          let payload = {};
          try {
            payload = JSON.parse(ev.data || '{}');
          } catch {
            payload = {};
          }
          if (typeof onUpdated === 'function') onUpdated(payload);
        };
        nextEs.addEventListener('state_changed', handleStateEvent);
        nextEs.addEventListener('decisions_updated', handleStateEvent);
        nextEs.addEventListener('update_available', (ev) => {
          let payload = {};
          try {
            payload = JSON.parse(ev.data || '{}');
          } catch {
            payload = {};
          }
          if (typeof onUpdateAvailable === 'function') onUpdateAvailable(payload);
        });
        nextEs.onerror = () => {
          if (es === nextEs) {
            nextEs.close();
            es = null;
            if (!retryTimer) {
              retryTimer = setTimeout(() => {
                retryTimer = null;
                connect();
              }, 3000);
            }
          }
        };
      } catch {
        // EventSource unavailable; periodic sync remains active.
      }
    }

    return { connect };
  }

  return {
    getConversationId,
    buildFileUrl,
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
