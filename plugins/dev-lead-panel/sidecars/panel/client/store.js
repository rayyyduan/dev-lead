/**
 * Frontend State Layer — Pure store, isolated host vs standalone scope persistence,
 * queue selectors, 5s undo state machine, and server+local in-flight reconciliation.
 * Zero DOM dependencies; directly unit-testable in Node.
 */

export const UNDO_WINDOW_MS = 5000;
export const SLOW_CONFIRM_MS = 30_000;
export const THEME_PREFERENCES = ['system', 'dark', 'light'];

const THEME_STORAGE_KEY = 'devLeadPanel.themePreference.v1';

export function normalizeThemePreference(value) {
  const v = String(value ?? '').trim().toLowerCase();
  if (v === 'dark' || v === 'light' || v === 'system') return v;
  if (v === 'auto') return 'system';
  return 'system';
}

export function parseThemeQueryParam(search) {
  if (!search) return null;
  try {
    const raw = String(search);
    const params = new URLSearchParams(raw.startsWith('?') ? raw : `?${raw}`);
    if (!params.has('theme')) return null;
    const v = String(params.get('theme') ?? '').trim().toLowerCase();
    if (v === 'dark' || v === 'light') return v;
    if (v === 'system' || v === 'auto') return 'system';
  } catch {
    // Ignore malformed search strings.
  }
  return null;
}

export function cycleThemePreference(current) {
  const normalized = normalizeThemePreference(current);
  const idx = THEME_PREFERENCES.indexOf(normalized);
  return THEME_PREFERENCES[(idx + 1) % THEME_PREFERENCES.length];
}

export function formatThemePreferenceLabel(pref) {
  switch (normalizeThemePreference(pref)) {
    case 'dark': return '深色';
    case 'light': return '浅色';
    default: return '跟随系统';
  }
}

export function createThemeStorage({ isInHost = false, localStorageRef = null } = {}) {
  const storage = !isInHost ? localStorageRef : null;
  return {
    key: THEME_STORAGE_KEY,
    load() {
      if (!storage) return 'system';
      try {
        const raw = storage.getItem(THEME_STORAGE_KEY);
        if (!raw) return 'system';
        return normalizeThemePreference(raw);
      } catch {
        return 'system';
      }
    },
    save(pref) {
      if (!storage) return;
      try {
        storage.setItem(THEME_STORAGE_KEY, normalizeThemePreference(pref));
      } catch {
        // Ignore storage errors inside restricted contexts.
      }
    },
  };
}

export function resolveEffectiveTheme({
  isInHost = false,
  hostBgLuminance = null,
  queryTheme = null,
  storedPreference = 'system',
  systemPrefersLight = false,
} = {}) {
  const hasHostLum = typeof hostBgLuminance === 'number' && Number.isFinite(hostBgLuminance);
  // Inside Antigravity host iframe: 100% follow host theme, ignoring standalone overrides.
  if (isInHost) {
    if (hasHostLum) return hostBgLuminance < 0.5 ? 'dark' : 'light';
    return systemPrefersLight ? 'light' : 'dark';
  }

  // Standalone browser: ?theme= query param > stored localStorage preference > system.
  if (queryTheme === 'dark' || queryTheme === 'light') return queryTheme;
  if (queryTheme === 'system') return systemPrefersLight ? 'light' : 'dark';

  const pref = normalizeThemePreference(storedPreference);
  if (pref === 'dark' || pref === 'light') return pref;
  if (hasHostLum) return hostBgLuminance < 0.5 ? 'dark' : 'light';
  return systemPrefersLight ? 'light' : 'dark';
}

export function createScopeStorage({
  isInHost = false,
  conversationId = '',
  localStorageRef = null,
  sessionStorageRef = null,
} = {}) {
  // Isolate host sidebar per conversation in sessionStorage so standalone browser
  // scope choices never override "sidebar defaults to current instance".
  const storage = isInHost ? sessionStorageRef : localStorageRef;
  const key = isInHost
    ? `devLeadPanel.hostScope.v1:${conversationId || 'unbound'}`
    : 'devLeadPanel.standaloneScope.v1';

  return {
    key,
    load() {
      if (!storage) return null;
      try {
        const raw = storage.getItem(key);
        if (!raw) return null;
        const parsed = JSON.parse(raw);
        if (parsed && (parsed.scope === 'current' || parsed.scope === 'all' || parsed.scope === 'lead')) {
          return { scope: parsed.scope, selectedLead: String(parsed.selectedLead || '') };
        }
      } catch {
        // Ignore storage errors inside restricted webviews.
      }
      return null;
    },
    save({ scope, selectedLead }) {
      if (!storage) return;
      try {
        storage.setItem(key, JSON.stringify({ scope, selectedLead: selectedLead || '' }));
      } catch {
        // Ignore storage errors.
      }
    },
  };
}

export function createPanelStore({ isInHost = false, scopeStorage = null } = {}) {
  const savedScope = scopeStorage ? scopeStorage.load() : null;

  const state = {
    isInHost,
    viewMode: 'triage', // 'triage' | 'overview'
    scope: savedScope ? savedScope.scope : 'auto', // 'auto' | 'current' | 'all' | 'lead'
    selectedLead: savedScope ? savedScope.selectedLead : '',
    userChoseScope: Boolean(savedScope),
    currentLead: null,
    panelUrl: '',
    instances: [],
    rawDecisions: [],
    snoozedCount: 0,
    snoozedItems: [],
    nextSnoozeUntilMs: null,
    totalPendingAll: 0,
    otherInstancesPendingCount: 0,
    totalInProgress: 0,
    totalInProgressAll: 0,
    totalAlerts: 0,
    totalAlertsAll: 0,
    overviewData: null,
    expandedSummaries: new Set(), // `${leadName}::${file}`
    expandedEvents: new Set(), // `${leadName}`
    updateStatus: null, // latest /api/update/status or SSE update_available payload
    updateBusy: false,
    updatePhase: 'idle', // 'idle' | 'checking' | 'applying' | 'restarting'
    activeKey: null,
    drafts: new Map(), // key -> { selectedOption, note, expanded }
    pendingUndos: [], // [{ key, item, selectedOption, note, expiresAt, timerId }]
    localInFlight: new Map(), // key -> { key, item, selectedOption, note, sentAtMs, delivery }
    serverInFlight: [], // [{ key, leadName, decisionId, title, owner, harness, delivery, sentAtMs, expiresAtMs, selectedOption, note }]
    lastError: null, // { message, retryEntry }
    preview: null, // { source, decisionKey, decisionTitle, evidenceIndex, evidence, fileUrl }
    letterScrollTop: 0,
    overviewScrollTop: 0,
    videoTimes: new Map(), // url -> seconds
    reportScrolls: new Map(), // url -> scrollTop
    reportCache: new Map(), // url -> markdown text
    isComposing: false,
    isTransitioning: false,
  };

  function persistScopeChoice() {
    if (scopeStorage) {
      scopeStorage.save({ scope: state.scope, selectedLead: state.selectedLead });
    }
  }

  function setScope(scope, selectedLead = '') {
    state.scope = scope;
    state.selectedLead = scope === 'lead' ? selectedLead : '';
    state.userChoseScope = true;
    persistScopeChoice();
  }

  function setViewMode(mode) {
    state.viewMode = mode === 'overview' ? 'overview' : 'triage';
    return state.viewMode;
  }

  function toggleSummaryExpanded(key) {
    if (!key) return false;
    if (state.expandedSummaries.has(key)) {
      state.expandedSummaries.delete(key);
      return false;
    }
    state.expandedSummaries.add(key);
    return true;
  }

  function toggleEventsExpanded(leadName) {
    if (!leadName) return false;
    if (state.expandedEvents.has(leadName)) {
      state.expandedEvents.delete(leadName);
      return false;
    }
    state.expandedEvents.add(leadName);
    return true;
  }

  function applyUpdateStatus(payload) {
    if (!payload || typeof payload !== 'object') return state.updateStatus;
    const prev = state.updateStatus && typeof state.updateStatus === 'object' ? state.updateStatus : {};
    state.updateStatus = {
      ...prev,
      ...payload,
    };
    return state.updateStatus;
  }

  function hasAvailableUpdate() {
    const st = state.updateStatus;
    if (!st || st.mode === 'off' || st.status === 'off' || st.restarting) return false;
    if (st.available === true) return true;
    if (st.status === 'update_available' || st.status === 'drift_detected') return true;
    if (st.driftDetected === true && st.status !== 'synced_local' && st.status !== 'updated') return true;
    return false;
  }

  function isDriftOnlyUpdate() {
    if (!hasAvailableUpdate()) return false;
    const st = state.updateStatus;
    const hasRemote = Boolean(st.status === 'update_available' || (st.behindCount > 0 && st.canFastForward));
    return Boolean(!hasRemote && (st.driftDetected === true || st.status === 'drift_detected'));
  }

  function setUpdateBusy(busy, phase = 'idle') {
    state.updateBusy = Boolean(busy);
    state.updatePhase = busy ? phase : 'idle';
  }

  function getHiddenKeys() {
    const hidden = new Set();
    for (const u of state.pendingUndos) hidden.add(u.key);
    for (const k of state.localInFlight.keys()) hidden.add(k);
    return hidden;
  }

  function getVisibleDecisions() {
    const hidden = getHiddenKeys();
    return state.rawDecisions.filter((d) => !hidden.has(d.key));
  }

  function getActiveDecision() {
    const list = getVisibleDecisions();
    if (list.length === 0) return { list, index: -1, item: null };
    let idx = list.findIndex((d) => d.key === state.activeKey);
    if (idx === -1) {
      idx = 0;
      state.activeKey = list[0].key;
    }
    return { list, index: idx, item: list[idx] };
  }

  function getDraft(key) {
    if (!state.drafts.has(key)) {
      state.drafts.set(key, { selectedOption: '', note: '', expanded: false });
    }
    return state.drafts.get(key);
  }

  /**
   * Merge persisted server in-flight entries with optimistic local in-flight entries.
   */
  function getCombinedInFlight() {
    const merged = new Map();
    for (const entry of state.serverInFlight) {
      merged.set(entry.key, {
        key: entry.key,
        leadName: entry.leadName,
        decisionId: entry.decisionId,
        title: entry.title,
        owner: entry.owner || '',
        harness: entry.harness || 'antigravity',
        delivery: entry.delivery || '',
        sentAtMs: entry.sentAtMs || Date.now(),
        selectedOption: entry.selectedOption || '',
        note: entry.note || '',
        persisted: true,
      });
    }
    for (const [key, entry] of state.localInFlight.entries()) {
      if (!merged.has(key)) {
        merged.set(key, {
          key,
          leadName: entry.item.leadName,
          decisionId: entry.item.decisionId,
          title: entry.item.title,
          owner: entry.item.owner || '',
          harness: entry.item.harness || 'antigravity',
          delivery: entry.delivery || '',
          sentAtMs: entry.sentAtMs,
          selectedOption: entry.selectedOption || '',
          note: entry.note || '',
          persisted: false,
        });
      }
    }
    return [...merged.values()].sort((a, b) => a.sentAtMs - b.sentAtMs);
  }

  function setLocalInFlightDelivery(key, delivery) {
    const entry = state.localInFlight.get(key);
    if (entry && typeof delivery === 'string') {
      entry.delivery = delivery;
    }
  }

  function applyServerDecisions(data) {
    state.currentLead = data.currentLead || null;
    state.panelUrl = data.panelUrl || '';
    state.instances = data.instances || [];
    state.rawDecisions = data.decisions || [];
    state.snoozedCount = data.snoozedCount || 0;
    state.snoozedItems = data.snoozedItems || [];
    state.nextSnoozeUntilMs = data.nextSnoozeUntilMs || null;
    state.serverInFlight = data.inFlightItems || [];
    state.totalPendingAll = data.totalPendingAll || 0;
    state.otherInstancesPendingCount = data.otherInstancesPendingCount || 0;
    state.totalInProgress = data.totalInProgress || 0;
    state.totalInProgressAll = data.totalInProgressAll || 0;
    state.totalAlerts = data.totalAlerts || 0;
    state.totalAlertsAll = data.totalAlertsAll || 0;

    // Resolve auto / stale scope after server response
    if (state.scope === 'auto') {
      state.scope = state.isInHost && state.currentLead ? 'current' : 'all';
    } else if (state.scope === 'current' && !state.currentLead) {
      state.scope = 'all';
    } else if (state.scope === 'lead' && !state.instances.some((i) => i.name === state.selectedLead)) {
      state.scope = state.currentLead && state.isInHost ? 'current' : 'all';
      state.selectedLead = '';
    }

    // Reconcile optimistic localInFlight: once server acknowledges (either moved into serverInFlight
    // or digested and removed from state.md), clear local shadow entry.
    const liveRawKeys = new Set(state.rawDecisions.map((d) => d.key));
    const serverInFlightKeys = new Set(state.serverInFlight.map((d) => d.key));
    for (const key of [...state.localInFlight.keys()]) {
      if (serverInFlightKeys.has(key) || !liveRawKeys.has(key)) {
        state.localInFlight.delete(key);
      }
    }
  }

  function applyServerOverview(data) {
    if (!data || typeof data !== 'object') {
      state.overviewData = null;
      return;
    }
    state.overviewData = data;
    if (typeof data.totalInProgress === 'number') {
      state.totalInProgress = data.totalInProgress;
    }
    if (typeof data.totalInProgressAll === 'number') {
      state.totalInProgressAll = data.totalInProgressAll;
    }
    if (typeof data.totalAlerts === 'number') {
      state.totalAlerts = data.totalAlerts;
    }
    if (typeof data.totalAlertsAll === 'number') {
      state.totalAlertsAll = data.totalAlertsAll;
    }
    if (data.currentLead !== undefined) {
      state.currentLead = data.currentLead || null;
    }
  }

  function enqueuePendingUndo(item, { selectedOption, note, nowMs = Date.now(), undoWindowMs = UNDO_WINDOW_MS } = {}) {
    if (!item || state.isTransitioning) return null;
    if (state.pendingUndos.some((u) => u.key === item.key)) return null;

    const { list, index } = getActiveDecision();
    const nextItem = list[index + 1] || list[index - 1] || null;
    const entry = {
      key: item.key,
      item,
      selectedOption: String(selectedOption || '').trim(),
      note: String(note || '').trim(),
      expiresAt: nowMs + undoWindowMs,
      timerId: null,
    };

    state.pendingUndos.push(entry);
    state.drafts.delete(item.key);
    return { entry, nextActiveKey: nextItem ? nextItem.key : null };
  }

  function popLatestPendingUndo() {
    if (state.pendingUndos.length === 0) return null;
    const entry = state.pendingUndos.pop();
    state.drafts.set(entry.key, {
      selectedOption: entry.selectedOption,
      note: entry.note,
      expanded: false,
    });
    state.activeKey = entry.key;
    return entry;
  }

  function beginCommitUndo(entry, nowMs = Date.now()) {
    const idx = state.pendingUndos.indexOf(entry);
    if (idx !== -1) state.pendingUndos.splice(idx, 1);
    state.localInFlight.set(entry.key, {
      key: entry.key,
      item: entry.item,
      selectedOption: entry.selectedOption,
      note: entry.note,
      sentAtMs: nowMs,
      delivery: '',
    });
  }

  function rollbackCommitFailure(entry, message) {
    state.localInFlight.delete(entry.key);
    state.drafts.set(entry.key, {
      selectedOption: entry.selectedOption,
      note: entry.note,
      expanded: false,
    });
    state.activeKey = entry.key;
    state.lastError = { message, retryEntry: entry };
  }

  function invalidateReportCache() {
    state.reportCache.clear();
  }

  return {
    state,
    setScope,
    setViewMode,
    toggleSummaryExpanded,
    toggleEventsExpanded,
    applyUpdateStatus,
    hasAvailableUpdate,
    isDriftOnlyUpdate,
    setUpdateBusy,
    persistScopeChoice,
    getHiddenKeys,
    getVisibleDecisions,
    getActiveDecision,
    getDraft,
    getCombinedInFlight,
    setLocalInFlightDelivery,
    applyServerDecisions,
    applyServerOverview,
    enqueuePendingUndo,
    popLatestPendingUndo,
    beginCommitUndo,
    rollbackCommitFailure,
    invalidateReportCache,
  };
}
