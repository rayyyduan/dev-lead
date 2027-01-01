/**
 * Frontend State Layer — Pure store, queue selectors, 5s undo state machine,
 * and server+local in-flight reconciliation. Re-exports theme & scope helpers
 * from `./theme.js`. Zero DOM dependencies; directly unit-testable in Node.
 */

export {
  THEME_PREFERENCES,
  createScopeStorage,
  createThemeStorage,
  cycleThemePreference,
  formatThemePreferenceLabel,
  normalizeThemePreference,
  parseThemeQueryParam,
  resolveEffectiveTheme,
} from './theme.js';

import { setHarnessMetadata } from './format.js';
import { normalizePluginSlots } from './render-plugin-slots.js';

export const UNDO_WINDOW_MS = 5000;
export const SLOW_CONFIRM_MS = 30_000;

export function createPanelStore({ isInHost = false, scopeStorage = null } = {}) {
  const savedScope = scopeStorage ? scopeStorage.load() : null;

  const state = {
    isInHost,
    layoutMode: 'desktop', // 'desktop' | 'mobile'
    layoutPreference: '', // '' | 'desktop' | 'mobile'
    mobileReceipts: new Map(),
    mobileAllTasksExpanded: false,
    mobileReportPreview: null,
    mobileSubtreeRootId: '',
    viewMode: 'triage', // 'triage' | 'overview'
    overviewGroupBy: 'status', // 'status' | 'instance'
    overviewInstanceFilter: '',
    overviewStatusFilter: 'active', // 'active' | 'all' | 'needs_you' | 'exception' | 'done'
    overviewFocusedTaskId: '',
    overviewExpandedNodes: new Set(),
    overviewCollapsedNodes: new Set(),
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
    pluginSlots: normalizePluginSlots(null),
    pluginActionBusyKey: '',
    pluginDrawerExpanded: false,
    pluginDrawerTabIndex: 0,
    expandedTasks: new Set(),
    expandedOrphans: new Set(),
    expandedSummaries: new Set(),
    expandedEvents: new Set(),
    updateStatus: null,
    updateBusy: false,
    updatePhase: 'idle',
    activeKey: null,
    drafts: new Map(),
    pendingUndos: [],
    localInFlight: new Map(),
    serverInFlight: [],
    lastError: null,
    preview: null,
    letterScrollTop: 0,
    overviewScrollTop: 0,
    videoTimes: new Map(),
    reportScrolls: new Map(),
    reportCache: new Map(),
    isComposing: false,
    isTransitioning: false,
  };

  function persistScopeChoice() {
    if (scopeStorage) scopeStorage.save({ scope: state.scope, selectedLead: state.selectedLead });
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

  function setLayoutMode(mode) {
    state.layoutMode = mode === 'mobile' ? 'mobile' : 'desktop';
    return state.layoutMode;
  }

  function setLayoutPreference(pref) {
    state.layoutPreference = pref === 'mobile' || pref === 'desktop' ? pref : '';
    return state.layoutPreference;
  }

  function upsertMobileReceipt(key, patch) {
    if (!key) return null;
    const prev = state.mobileReceipts.get(key) || { key };
    const next = { ...prev, ...patch, key, updatedAtMs: Date.now() };
    state.mobileReceipts.set(key, next);
    return next;
  }

  function removeMobileReceipt(key) {
    return state.mobileReceipts.delete(key);
  }

  function toggleSetKey(setRef, key) {
    if (!key) return false;
    if (setRef.has(key)) {
      setRef.delete(key);
      return false;
    }
    setRef.add(key);
    return true;
  }

  const toggleTaskExpanded = (key) => toggleSetKey(state.expandedTasks, key);
  const toggleOrphansExpanded = (leadName) => toggleSetKey(state.expandedOrphans, leadName);
  const toggleSummaryExpanded = (key) => toggleSetKey(state.expandedSummaries, key);
  const toggleEventsExpanded = (leadName) => toggleSetKey(state.expandedEvents, leadName);

  function setOverviewGroupBy(mode) {
    state.overviewGroupBy = mode === 'instance' ? 'instance' : 'status';
    return state.overviewGroupBy;
  }

  function setOverviewInstanceFilter(leadName = '') {
    state.overviewInstanceFilter = String(leadName || '').trim();
    return state.overviewInstanceFilter;
  }

  function setOverviewStatusFilter(mode = 'active') {
    const clean = String(mode || 'active').trim().toLowerCase();
    state.overviewStatusFilter = ['active', 'all', 'needs_you', 'exception', 'done'].includes(clean) ? clean : 'active';
    return state.overviewStatusFilter;
  }

  function setOverviewFocusedTask(taskId = '') {
    state.overviewFocusedTaskId = String(taskId || '').trim();
    return state.overviewFocusedTaskId;
  }

  function setOverviewNodeExpanded(taskId, expand) {
    const id = String(taskId || '').trim();
    if (!id) return false;
    if (expand) {
      state.overviewExpandedNodes.add(id);
      state.overviewCollapsedNodes.delete(id);
      return true;
    }
    state.overviewExpandedNodes.delete(id);
    state.overviewCollapsedNodes.add(id);
    return false;
  }

  function expandOverviewAncestors(ancestorIds = []) {
    for (const id of ancestorIds) {
      if (id) {
        state.overviewExpandedNodes.add(id);
        state.overviewCollapsedNodes.delete(id);
      }
    }
  }

  function expandAllOverviewNodes(parentIds = []) {
    state.overviewCollapsedNodes.clear();
    for (const id of parentIds) if (id) state.overviewExpandedNodes.add(id);
  }

  function collapseAllOverviewNodes(parentIds = []) {
    state.overviewExpandedNodes.clear();
    for (const id of parentIds) if (id) state.overviewCollapsedNodes.add(id);
  }

  function applyUpdateStatus(payload) {
    if (!payload || typeof payload !== 'object') return state.updateStatus;
    const prev = state.updateStatus && typeof state.updateStatus === 'object' ? state.updateStatus : {};
    state.updateStatus = { ...prev, ...payload };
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
    if (entry && typeof delivery === 'string') entry.delivery = delivery;
  }

  function applyServerDecisions(data) {
    state.currentLead = data.currentLead || null;
    state.panelUrl = data.panelUrl || '';
    if (data.harnesses && typeof data.harnesses === 'object') setHarnessMetadata(data.harnesses);
    if (data.pluginSlots !== undefined) state.pluginSlots = normalizePluginSlots(data.pluginSlots);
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

    if (state.scope === 'auto') {
      state.scope = state.isInHost && state.currentLead ? 'current' : 'all';
    } else if (state.scope === 'current' && !state.currentLead) {
      state.scope = 'all';
    } else if (state.scope === 'lead' && !state.instances.some((i) => i.name === state.selectedLead)) {
      state.scope = state.currentLead && state.isInHost ? 'current' : 'all';
      state.selectedLead = '';
    }

    const liveRawKeys = new Set(state.rawDecisions.map((d) => d.key));
    const serverInFlightKeys = new Set(state.serverInFlight.map((d) => d.key));
    for (const key of [...state.localInFlight.keys()]) {
      if (serverInFlightKeys.has(key) || !liveRawKeys.has(key)) state.localInFlight.delete(key);
    }
  }

  function applyServerOverview(data) {
    if (!data || typeof data !== 'object') {
      state.overviewData = null;
      return;
    }
    state.overviewData = data;
    if (data.harnesses && typeof data.harnesses === 'object') setHarnessMetadata(data.harnesses);
    if (data.pluginSlots !== undefined) state.pluginSlots = normalizePluginSlots(data.pluginSlots);
    if (typeof data.totalInProgress === 'number') state.totalInProgress = data.totalInProgress;
    if (typeof data.totalInProgressAll === 'number') state.totalInProgressAll = data.totalInProgressAll;
    if (typeof data.totalAlerts === 'number') state.totalAlerts = data.totalAlerts;
    if (typeof data.totalAlertsAll === 'number') state.totalAlertsAll = data.totalAlertsAll;
    if (data.currentLead !== undefined) state.currentLead = data.currentLead || null;
  }

  function setPluginActionBusy(key = '') {
    state.pluginActionBusyKey = String(key || '');
  }

  function togglePluginDrawer() {
    state.pluginDrawerExpanded = !state.pluginDrawerExpanded;
    return state.pluginDrawerExpanded;
  }

  function selectPluginDrawerTab(index) {
    state.pluginDrawerTabIndex = Math.max(0, Number(index) || 0);
    state.pluginDrawerExpanded = true;
    return state.pluginDrawerTabIndex;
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
    state.drafts.set(entry.key, { selectedOption: entry.selectedOption, note: entry.note, expanded: false });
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
    state.drafts.set(entry.key, { selectedOption: entry.selectedOption, note: entry.note, expanded: false });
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
    setLayoutMode,
    setLayoutPreference,
    upsertMobileReceipt,
    removeMobileReceipt,
    toggleTaskExpanded,
    toggleOrphansExpanded,
    toggleSummaryExpanded,
    toggleEventsExpanded,
    setOverviewGroupBy,
    setOverviewInstanceFilter,
    setOverviewStatusFilter,
    setOverviewFocusedTask,
    setOverviewNodeExpanded,
    expandOverviewAncestors,
    expandAllOverviewNodes,
    collapseAllOverviewNodes,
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
    setPluginActionBusy,
    togglePluginDrawer,
    selectPluginDrawerTab,
    enqueuePendingUndo,
    popLatestPendingUndo,
    beginCommitUndo,
    rollbackCommitFailure,
    invalidateReportCache,
  };
}
