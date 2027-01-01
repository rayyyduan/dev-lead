/**
 * Frontend Application Controller — Slim orchestration entrypoint wiring
 * theme sync, store, API/SSE transport, Quick Look, view renderer, update flow,
 * 5s undo decision pipeline, snooze/in-flight actions, and keyboard bindings.
 */

import { createPanelApi, detectIsInHost } from './client/api.js';
import { createBootRecovery } from './client/boot-recovery.js';
import { escHtml } from './client/format.js';
import { bindKeyboardAndDomEvents } from './client/keyboard.js';
import { copyTextQuietly, createPopoverController, openExternalUrl } from './client/popovers.js';
import { createMobileController } from './client/mobile-controller.js';
import { createOverviewController } from './client/overview-drawer.js';
import { createQuickLookController } from './client/quicklook.js';
import { createRenderer } from './client/renderer.js';
import { UNDO_WINDOW_MS, createPanelStore, createScopeStorage } from './client/store.js';
import { createThemeSyncController } from './client/theme-sync.js';
import { createUpdateController } from './client/update-controller.js';

const $ = (id) => document.getElementById(id);
const isInHost = detectIsInHost();
const WIDE_MQ = window.matchMedia('(min-width: 900px)');

const localStorageRef = (() => { try { return window.localStorage; } catch { return null; } })();
const sessionStorageRef = (() => { try { return window.sessionStorage; } catch { return null; } })();
const themeSync = createThemeSyncController({ isInHost, localStorageRef });
const popovers = createPopoverController({ $ });
const api = createPanelApi({ isInHost });
const scopeStorage = createScopeStorage({ isInHost, conversationId: api.getConversationId(), localStorageRef, sessionStorageRef });
const store = createPanelStore({ isInHost, scopeStorage });
const { state } = store;

let overviewRequestSeq = 0;
let renderer;
const mobileCtrl = createMobileController({
  store, api, getRenderer: () => renderer, popovers, isInHost, localStorageRef, fetchDecisions, fetchOverview,
  isBooted: () => bootRecovery.hasLoadedOnce(),
  onUnauthorized: () => bootRecovery.showReloadRequired(),
});

function focusConversation(item) {
  if (!item) return;
  if (isInHost && window.sidecar?.ui?.toggleConversation && item.owner) {
    window.sidecar.ui.toggleConversation(item.owner);
    return;
  }
  const leadName = item.leadName || item.name || '';
  const ownerShort = item.owner ? item.owner.slice(0, 8) : '未绑定会话';
  const suffix = item.title ? `继续追问「${item.title}」` : '查看进度';
  if (!$('triage-view').classList.contains('hidden')) {
    const hint = $('followup-hint');
    hint.innerHTML = `请在 Antigravity 中切换至大管家实例 <strong>${escHtml(leadName)}</strong>（会话 <code>${escHtml(ownerShort)}</code>）${escHtml(suffix)}。`;
    popovers.closeAllPopovers('followup-hint');
    hint.classList.remove('hidden');
  } else {
    renderer.showInfoToast(`请在 Antigravity 中切换至「${leadName}」（会话 ${ownerShort}）${suffix}`);
  }
}

function enterOverview({ switchToAll = false } = {}) {
  popovers.closeAllPopovers();
  quickLook.closePreview({ rerender: false });
  if (switchToAll) { store.setScope('all', ''); fetchDecisions({ silent: true }); }
  store.setViewMode('overview');
  if (bootRecovery.hasLoadedOnce()) renderer.renderAll();
  else renderer.renderTopbar();
  fetchOverview();
}

function exitOverview() {
  popovers.closeAllPopovers();
  quickLook.closePreview({ rerender: false });
  store.setViewMode('triage');
  if (bootRecovery.hasLoadedOnce()) renderer.renderAll();
  else { renderer.renderTopbar(); fetchDecisions(); }
}

const toggleOverview = () => (state.viewMode === 'overview' ? exitOverview() : enterOverview());

const quickLook = createQuickLookController({
  $, store, api, wideMq: WIDE_MQ, isInHost,
  openExternalUrl: (url) => openExternalUrl(url, { isInHost }),
  onAfterChange({ restoreLetterScroll }) {
    if (state.viewMode === 'overview') {
      renderer.renderOverview();
      if (restoreLetterScroll && state.overviewScrollTop > 0) {
        const scroller = $('overview-scroll');
        if (scroller) scroller.scrollTop = state.overviewScrollTop;
      }
      return;
    }
    const { item } = store.getActiveDecision();
    if (!item) return;
    renderer.renderDecisionLetter(item);
    if (restoreLetterScroll && state.letterScrollTop > 0) {
      const scroller = $('letter-scroll');
      if (scroller) scroller.scrollTop = state.letterScrollTop;
    }
  },
});

const overviewCtrl = createOverviewController({
  $, store, quickLook, getRenderer: () => renderer, popovers, focusConversation, enterOverview, fetchDecisions,
});

renderer = createRenderer({
  $, store, api, isInHost,
  callbacks: {
    onSelectScope(scope, lead) {
      store.setScope(scope, lead);
      popovers.closeAllPopovers();
      quickLook.closePreview({ rerender: false });
      fetchDecisions();
      if (state.viewMode === 'overview') fetchOverview();
    },
    async onUnsnoozeAll() { popovers.closeAllPopovers(); await unsnoozeAll(); },
    async onUnsnoozeOne(key) { popovers.closeAllPopovers(); await unsnoozeOne(key); },
    async onCopyPanelUrl(copyBtn) {
      const ok = await copyTextQuietly(state.panelUrl || window.location.href);
      const status = copyBtn.querySelector('#copy-url-status');
      if (status) status.textContent = ok ? '已复制' : '复制失败';
      setTimeout(() => popovers.closeAllPopovers(), 700);
    },
    getThemePreference: themeSync.getThemePreference,
    onCycleTheme: themeSync.cycleStandaloneTheme,
    async onCheckUpdate() { await updateCtrl.checkForUpdatesManual(); },
    async onApplyUpdate() { await updateCtrl.applyPanelUpdate(); },
    onJumpToDecision(key) { jumpToDecision(key); popovers.closeAllPopovers(); },
    onFocusConversation(entry) { popovers.closeAllPopovers(); focusConversation(entry); },
    async onReleaseInFlight(key) { popovers.closeAllPopovers(); await releaseInFlight(key); },
    onClosePreviewSilent() { quickLook.closePreview({ rerender: false }); },
    onSyncPreviewForDecision(item) { quickLook.syncPreviewForDecision(item); },
    onOpenExternalUrl: (url) => openExternalUrl(url, { isInHost }),
    onOpenEvidence(item, idx) { quickLook.openEvidence(item, idx); },
    onToggleOption(item, label, opts) { toggleOption(item, label, opts); },
    onQuickSendOption(item, label) { quickSendOption(item, label); },
    onOpenOverview(opts) { enterOverview(opts); },
    onJumpToInstanceTriage(inst) {
      if (!inst) return;
      popovers.closeAllPopovers();
      quickLook.closePreview({ rerender: false });
      store.setScope(inst.isCurrent ? 'current' : 'lead', inst.isCurrent ? '' : inst.name);
      store.setViewMode('triage');
      fetchDecisions();
    },
    onToggleTask: (k) => { store.toggleTaskExpanded(k); renderer.renderOverview(); },
    onToggleOrphans: (l) => { store.toggleOrphansExpanded(l); renderer.renderOverview(); },
    onToggleSummary: (k) => { store.toggleSummaryExpanded(k); renderer.renderOverview(); },
    onToggleEvents: (l) => { store.toggleEventsExpanded(l); renderer.renderOverview(); },
    ...overviewCtrl.callbacks,
    onRunPluginAction: runPluginSlotAction,
    onTogglePluginDrawer: () => { store.togglePluginDrawer(); renderer.renderPluginDrawer(); },
    onSelectPluginDrawerTab: (i) => { store.selectPluginDrawerTab(i); renderer.renderPluginDrawer(); },
    ...mobileCtrl.callbacks,
  },
});

async function runPluginSlotAction({ pluginId, actionId, cardId = '' } = {}) {
  if (!pluginId || !actionId || state.pluginActionBusyKey) return;
  const busyKey = `${pluginId}::${actionId}`;
  store.setPluginActionBusy(busyKey);
  renderer.renderPluginDrawer();
  if (state.viewMode === 'overview') renderer.renderOverview();
  try {
    const res = await api.runPluginAction(pluginId, actionId, cardId ? { cardId } : {});
    const summary = typeof res?.result?.summary === 'string' && res.result.summary.trim()
      ? res.result.summary.trim()
      : '插件动作已执行';
    renderer.showInfoToast(summary);
    await refreshActiveViews();
  } catch (err) {
    bootRecovery.handleActionError('插件动作失败', err);
  } finally {
    store.setPluginActionBusy('');
    renderer.renderPluginDrawer();
    if (state.viewMode === 'overview') renderer.renderOverview();
  }
}

const bootRecovery = createBootRecovery({ api, renderer });
const updateCtrl = createUpdateController({ $, store, api, renderer, closeAllPopovers: popovers.closeAllPopovers });

async function refreshActiveViews() {
  await fetchDecisions({ silent: true });
  if (state.viewMode === 'overview' || state.layoutMode === 'mobile') await fetchOverview({ silent: true });
}

const sse = api.createSseController({
  onConnected(payload) { bootRecovery.handleSseConnected(payload, { onPidChanged: refreshActiveViews }); },
  onServerRestart(info) { bootRecovery.handleServerRestart(info, { onPidChanged: refreshActiveViews }); },
  onUpdated(payload) {
    if (!payload?.reason || payload.reason === 'fs' || payload.reason === 'rev') {
      store.invalidateReportCache();
      quickLook.refreshActiveReportIfOpen();
    }
    refreshActiveViews();
  },
  onUpdateAvailable(payload) { updateCtrl.handleSseUpdateEvent(payload); },
});

async function fetchDecisions({ silent = false } = {}) {
  try {
    const data = await bootRecovery.runWithAuthRecovery(() =>
      api.fetchDecisions({ scope: state.scope, selectedLead: state.selectedLead }),
    );
    store.applyServerDecisions(data);
    sse.connect();
    renderer.renderAll();
    bootRecovery.markBooted();
    if (!updateCtrl.isInitiallyChecked()) updateCtrl.checkUpdateStatusSilent();
  } catch (err) {
    bootRecovery.handleLoadError(err, { silent, prefix: '加载失败', onRetry: () => fetchDecisions({ silent: false }) });
  }
}

async function fetchOverview({ silent = false } = {}) {
  const reqId = ++overviewRequestSeq;
  try {
    const data = await bootRecovery.runWithAuthRecovery(() =>
      api.fetchOverview({ scope: state.scope, selectedLead: state.selectedLead }),
    );
    if (reqId !== overviewRequestSeq) return;
    store.applyServerOverview(data);
    if (!bootRecovery.hasLoadedOnce()) {
      sse.connect();
      renderer.renderAll();
      bootRecovery.markBooted();
      return;
    }
    renderer.renderTopbar();
    if (state.layoutMode === 'mobile') renderer.renderMobileView();
    else if (state.viewMode === 'overview') {
      renderer.renderOverview();
      overviewCtrl.consumePendingReveal();
      overviewCtrl.syncOpenDrawer();
    }
  } catch (err) {
    if (!bootRecovery.hasLoadedOnce() && state.viewMode === 'overview') {
      bootRecovery.handleLoadError(err, { silent, prefix: '加载在途总览失败', onRetry: () => fetchOverview({ silent: false }) });
      return;
    }
    bootRecovery.handleActionError('加载在途总览失败', err, { silent });
  }
}

function toggleOption(item, optionLabel, { focusInput = false } = {}) {
  const draft = store.getDraft(item.key);
  draft.selectedOption = draft.selectedOption === optionLabel ? '' : optionLabel;
  renderer.renderComposer(item);
  if (focusInput) $('composer-input').focus();
}

function animateQueueStep(fn) {
  const triage = $('triage-view');
  state.isTransitioning = true;
  triage.classList.add('is-transitioning');
  setTimeout(() => {
    try { fn(); } finally {
      requestAnimationFrame(() => {
        triage.classList.remove('is-transitioning');
        state.isTransitioning = false;
      });
    }
  }, 150);
}

function submitDecisionPayload(item, { selectedOption, note }) {
  if (state.isTransitioning || !item) return;
  const cleanOption = String(selectedOption || '').trim();
  const cleanNote = String(note || '').trim();
  if (!cleanOption && !cleanNote) return;

  popovers.closeAllPopovers();
  const hadWidePreview = Boolean(WIDE_MQ.matches && state.preview && state.preview.source === 'triage');
  if (!hadWidePreview && state.preview && state.preview.decisionKey === item.key) {
    quickLook.closePreview({ rerender: false });
  }
  renderer.hideErrorToast();

  const queued = store.enqueuePendingUndo(item, { selectedOption: cleanOption, note: cleanNote, undoWindowMs: UNDO_WINDOW_MS });
  if (!queued) return;

  const { entry, nextActiveKey } = queued;
  entry.timerId = setTimeout(() => {
    const idx = state.pendingUndos.indexOf(entry);
    if (idx !== -1) state.pendingUndos.splice(idx, 1);
    renderer.renderUndoBar();
    refreshActiveViews();
  }, UNDO_WINDOW_MS);

  animateQueueStep(() => {
    state.activeKey = nextActiveKey;
    if (hadWidePreview) quickLook.syncPreviewForDecision(store.getActiveDecision().item);
    renderer.renderAll();
  });
  entry.commitPromise = commitDecision(entry);
}

function submitCurrentDecision() {
  if (state.isTransitioning) return;
  const { item } = store.getActiveDecision();
  if (!item) return;
  const draft = store.getDraft(item.key);
  submitDecisionPayload(item, { selectedOption: draft.selectedOption, note: draft.note });
}
const quickSendOption = (item, optionLabel) => { if (!state.isTransitioning && item && optionLabel) submitDecisionPayload(item, { selectedOption: optionLabel, note: store.getDraft(item.key).note }); };

async function undoLatestDecision() {
  const entry = store.popLatestPendingUndo();
  if (!entry) return;
  clearTimeout(entry.timerId);
  entry.undoneRequested = true;
  if (state.viewMode === 'overview') {
    quickLook.closePreview({ rerender: false });
    store.setViewMode('triage');
  }
  try {
    if (entry.commitPromise) await entry.commitPromise;
    if (entry.deliveryId || entry.committed) {
      await api.undoDecision({ deliveryId: entry.deliveryId || '', leadName: entry.item?.leadName || '', decisionId: entry.item?.decisionId || '', key: entry.key || '', reason: 'panel_user_undo' });
    }
    state.localInFlight.delete(entry.key);
    await refreshActiveViews();
    state.activeKey = entry.key;
    renderer.renderAll();
  } catch (err) {
    bootRecovery.handleActionError('撤销失败', err);
    await refreshActiveViews();
  }
}

async function commitDecision(entry) {
  try {
    const res = await api.submitDecision(entry);
    entry.committed = true;
    entry.deliveryId = res?.deliveryId || '';
    if (typeof res?.undoUntilMs === 'number' && res.undoUntilMs > Date.now()) entry.expiresAt = res.undoUntilMs;
    if (!entry.undoneRequested) await refreshActiveViews();
  } catch (err) {
    const idx = state.pendingUndos.indexOf(entry);
    if (idx !== -1) state.pendingUndos.splice(idx, 1);
    clearTimeout(entry.timerId);
    store.rollbackCommitFailure(entry, `发送失败（${entry.item.title}）：${err.message || err}`);
    renderer.renderAll();
    if (bootRecovery.isUnauthorizedError(err)) bootRecovery.showReloadRequired();
    else renderer.showErrorToast(state.lastError.message, entry);
  }
}

window.addEventListener('pagehide', () => { for (const e of state.pendingUndos.splice(0, state.pendingUndos.length)) clearTimeout(e.timerId); });

async function snoozeCurrent(duration) {
  if (state.isTransitioning) return;
  const { list, index, item } = store.getActiveDecision();
  if (!item) return;
  popovers.closeAllPopovers();

  const nextItem = list[index + 1] || list[index - 1] || null;
  const hadWidePreview = Boolean(WIDE_MQ.matches && state.preview && state.preview.source === 'triage');
  try {
    await api.snoozeDecision({ leadName: item.leadName, decisionId: item.decisionId, key: item.key, duration });
    if (!hadWidePreview && state.preview && state.preview.decisionKey === item.key) quickLook.closePreview({ rerender: false });
    animateQueueStep(() => {
      state.activeKey = nextItem ? nextItem.key : null;
      if (hadWidePreview) quickLook.syncPreviewForDecision(nextItem);
      fetchDecisions({ silent: true });
    });
  } catch (err) {
    bootRecovery.handleActionError('延后失败', err);
  }
}

async function unsnoozeAll() {
  try {
    const firstRestoredKey = state.snoozedItems.length > 0 ? state.snoozedItems[0].key : null;
    const body = { all: true };
    if (state.scope === 'current' && state.currentLead) body.leadName = state.currentLead;
    if (state.scope === 'lead' && state.selectedLead) body.leadName = state.selectedLead;
    await api.unsnoozeDecision(body);
    if (firstRestoredKey) state.activeKey = firstRestoredKey;
    await refreshActiveViews();
  } catch (err) {
    bootRecovery.handleActionError('恢复失败', err);
  }
}

async function unsnoozeOne(key) {
  try {
    await api.unsnoozeDecision({ key });
    state.activeKey = key;
    if (state.viewMode === 'overview') store.setViewMode('triage');
    await refreshActiveViews();
  } catch (err) { bootRecovery.handleActionError('恢复失败', err); }
}

async function releaseInFlight(key) {
  try {
    await api.clearPendingAck({ key });
    state.localInFlight.delete(key);
    state.activeKey = key;
    await refreshActiveViews();
  } catch (err) { bootRecovery.handleActionError('放回失败', err); }
}

function jumpToDecision(key) {
  if (!key || key === state.activeKey) return;
  state.activeKey = key;
  const { item } = store.getActiveDecision();
  if (state.preview && state.preview.source === 'triage') quickLook.syncPreviewForDecision(item);
  renderer.renderAll();
}

function stepDecision(delta) {
  const { list, index } = store.getActiveDecision();
  if (list.length <= 1) return;
  const nextIdx = index + delta;
  if (nextIdx >= 0 && nextIdx < list.length) jumpToDecision(list[nextIdx].key);
}

bindKeyboardAndDomEvents({
  $, store, wideMq: WIDE_MQ, quickLook, renderer, popovers,
  actions: {
    enterOverview, exitOverview, toggleOverview, stepDecision, submitCurrentDecision,
    undoLatestDecision, commitDecision, focusConversation, snoozeCurrent, toggleOption,
    stepOverviewRow: overviewCtrl.stepRow, expandOrDescendOverviewRow: overviewCtrl.expandOrDescendRow,
    collapseOrAscendOverviewRow: overviewCtrl.collapseOrAscendRow, openFocusedOverviewDrawer: overviewCtrl.openFocusedDrawer,
    reloadPanel: bootRecovery.reloadPanel,
  },
});

mobileCtrl.bindViewportListeners();
setInterval(() => { if (state.pendingUndos.length > 0) renderer.renderUndoBar(); mobileCtrl.tickReceipts(); }, 250);
setInterval(() => {
  if (state.viewMode === 'overview') {
    renderer.refreshOverviewTimestamps();
  } else {
    const { item } = store.getActiveDecision();
    if (item && !$('triage-view').classList.contains('hidden')) { renderer.renderWaitTime(item); renderer.renderQueueRail(); }
  }
  if (state.nextSnoozeUntilMs && Date.now() >= state.nextSnoozeUntilMs) fetchDecisions({ silent: true });
}, 15_000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) refreshActiveViews(); });
fetchDecisions();
if (state.layoutMode === 'mobile') fetchOverview({ silent: true });
