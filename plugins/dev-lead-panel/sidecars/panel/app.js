/**
 * Frontend Application Controller — Wires theme sync, store, transport API,
 * Quick Look 3-column workbench, view renderer, one-click recommended send,
 * hot-update polling loop, keyboard triage flow, transition lock, and pagehide flush.
 */

import { createPanelApi, detectIsInHost } from './client/api.js';
import { escHtml } from './client/format.js';
import { createQuickLookController } from './client/quicklook.js';
import { autoGrowTextarea, createRenderer } from './client/renderer.js';
import {
  UNDO_WINDOW_MS,
  createPanelStore,
  createScopeStorage,
  createThemeStorage,
  cycleThemePreference,
  parseThemeQueryParam,
  resolveEffectiveTheme,
} from './client/store.js';

const $ = (id) => document.getElementById(id);
const isInHost = detectIsInHost();
const WIDE_MQ = window.matchMedia('(min-width: 900px)');
const HOT_RESTART_POLL_TIMEOUT_MS = 10_000;
const HOT_RESTART_POLL_INTERVAL_MS = 400;

const localStorageRef = (() => {
  try { return window.localStorage; } catch { return null; }
})();
const sessionStorageRef = (() => {
  try { return window.sessionStorage; } catch { return null; }
})();

// ---------- Theme Sync (Host theme-change + Standalone preference / ?theme=) ----------
const lightMedia = window.matchMedia('(prefers-color-scheme: light)');
const themeStorage = createThemeStorage({ isInHost, localStorageRef });
let storedThemePref = themeStorage.load();
let activeQueryTheme = isInHost ? null : parseThemeQueryParam(window.location.search);

function readHostBgLuminance() {
  const hostBg = document.documentElement.style.getPropertyValue('--background').trim();
  if (!hostBg) return null;
  const probe = document.createElement('span');
  probe.style.cssText = 'position:absolute;visibility:hidden;color:var(--background)';
  document.documentElement.appendChild(probe);
  const computed = getComputedStyle(probe).color;
  probe.remove();
  const nums = (computed.match(/[\d.]+/g) || []).map(Number);
  if (nums.length < 3) return null;
  const scale = computed.startsWith('color(') ? 1 : 255;
  const [r, g, b] = nums.slice(0, 3).map((v) => v / scale);
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function getThemePreference() {
  if (isInHost) return 'system';
  return activeQueryTheme || storedThemePref;
}

function syncTheme() {
  const effective = resolveEffectiveTheme({
    isInHost,
    hostBgLuminance: readHostBgLuminance(),
    queryTheme: activeQueryTheme,
    storedPreference: storedThemePref,
    systemPrefersLight: lightMedia.matches,
  });
  document.documentElement.dataset.theme = effective;
}

function cycleStandaloneTheme() {
  if (isInHost) return 'system';
  const next = cycleThemePreference(getThemePreference());
  activeQueryTheme = null;
  storedThemePref = next;
  themeStorage.save(next);
  try {
    const cleaned = new URL(window.location.href);
    if (cleaned.searchParams.has('theme')) {
      cleaned.searchParams.delete('theme');
      window.history.replaceState(null, '', `${cleaned.pathname}${cleaned.search}${cleaned.hash}`);
    }
  } catch {
    // Ignore restricted history APIs.
  }
  syncTheme();
  return next;
}

syncTheme();
new MutationObserver(syncTheme).observe(document.documentElement, {
  attributes: true,
  attributeFilter: ['style'],
});
window.addEventListener('message', (event) => {
  if (event.data && event.data.type === 'theme-change') {
    queueMicrotask(syncTheme);
  }
});
if (typeof lightMedia.addEventListener === 'function') {
  lightMedia.addEventListener('change', syncTheme);
}

// ---------- Core Modules Wiring ----------
const api = createPanelApi({ isInHost });
const scopeStorage = createScopeStorage({
  isInHost,
  conversationId: api.getConversationId(),
  localStorageRef,
  sessionStorageRef,
});
const store = createPanelStore({ isInHost, scopeStorage });
const { state } = store;

// ---------- Popover Management ----------
const POPOVER_IDS = ['scope-menu', 'queue-popover', 'inflight-popover', 'snooze-menu', 'followup-hint'];
const POPOVER_TRIGGERS = {
  'scope-menu': 'scope-btn',
  'queue-popover': 'queue-btn',
  'inflight-popover': 'inflight-btn',
  'snooze-menu': 'btn-snooze',
};

function getOpenPopoverId() {
  return (
    POPOVER_IDS.find((id) => {
      const el = $(id);
      return el && !el.classList.contains('hidden');
    }) || null
  );
}

function getPopoverFocusableItems(popEl) {
  if (!popEl) return [];
  return [...popEl.querySelectorAll('button:not(:disabled)')];
}

function focusPopoverItem(popId, preferredIndex = null) {
  const popEl = $(popId);
  const items = getPopoverFocusableItems(popEl);
  if (items.length === 0) return;
  let targetIdx = preferredIndex;
  if (targetIdx === null) {
    const activeIdx = items.findIndex((el) => el.classList.contains('is-current') || el.classList.contains('is-active'));
    targetIdx = activeIdx !== -1 ? activeIdx : 0;
  }
  const clamped = ((targetIdx % items.length) + items.length) % items.length;
  items[clamped].focus();
}

function closeAllPopovers(exceptId = null, { restoreFocus = false } = {}) {
  const openId = restoreFocus ? getOpenPopoverId() : null;
  const openEl = openId ? $(openId) : null;
  const hadFocusInside = Boolean(openEl && openEl.contains(document.activeElement));

  for (const id of POPOVER_IDS) {
    if (id === exceptId) continue;
    const el = $(id);
    if (el) el.classList.add('hidden');
  }
  if (exceptId !== 'scope-menu') $('scope-btn')?.setAttribute('aria-expanded', 'false');
  if (exceptId !== 'queue-popover') $('queue-btn')?.setAttribute('aria-expanded', 'false');
  if (exceptId !== 'inflight-popover') $('inflight-btn')?.setAttribute('aria-expanded', 'false');
  if (exceptId !== 'snooze-menu') $('btn-snooze')?.setAttribute('aria-expanded', 'false');

  if (restoreFocus && hadFocusInside && openId && openId !== exceptId && POPOVER_TRIGGERS[openId]) {
    $(POPOVER_TRIGGERS[openId])?.focus();
  }
}

function hasOpenPopover() {
  return Boolean(getOpenPopoverId());
}

function openExternalUrl(url) {
  if (!url || !/^https?:\/\//i.test(url)) return;
  if (isInHost && window.sidecar?.ui?.openExternal) {
    window.sidecar.ui.openExternal(url);
    return;
  }
  window.open(url, '_blank', 'noopener,noreferrer');
}

async function copyTextQuietly(text) {
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fallback below.
  }
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.cssText = 'position:fixed;opacity:0;pointer-events:none';
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand('copy');
    ta.remove();
    return ok;
  } catch {
    return false;
  }
}

function focusConversation(item) {
  if (!item) return;
  if (isInHost && window.sidecar?.ui?.toggleConversation && item.owner) {
    window.sidecar.ui.toggleConversation(item.owner);
    return;
  }
  const leadName = item.leadName || item.name || '';
  const ownerShort = item.owner ? item.owner.slice(0, 8) : '未绑定会话';
  const suffix = item.title ? `继续追问「${item.title}」` : '查看进度';
  const triageVisible = !$('triage-view').classList.contains('hidden');
  if (triageVisible) {
    const hint = $('followup-hint');
    hint.innerHTML = `请在 Antigravity 中切换至大管家实例 <strong>${escHtml(leadName)}</strong>（会话 <code>${escHtml(ownerShort)}</code>）${escHtml(suffix)}。`;
    closeAllPopovers('followup-hint');
    hint.classList.remove('hidden');
  } else {
    renderer.showInfoToast(`请在 Antigravity 中切换至「${leadName}」（会话 ${ownerShort}）${suffix}`);
  }
}

let overviewRequestSeq = 0;
let initialUpdateChecked = false;
let hotRestartPolling = false;

function enterOverview({ switchToAll = false } = {}) {
  closeAllPopovers();
  quickLook.closePreview({ rerender: false });
  if (switchToAll) {
    store.setScope('all', '');
    fetchDecisions({ silent: true });
  }
  store.setViewMode('overview');
  renderer.renderAll();
  fetchOverview();
}

function exitOverview() {
  closeAllPopovers();
  quickLook.closePreview({ rerender: false });
  store.setViewMode('triage');
  renderer.renderAll();
}

function toggleOverview() {
  if (state.viewMode === 'overview') {
    exitOverview();
  } else {
    enterOverview();
  }
}

const quickLook = createQuickLookController({
  $,
  store,
  api,
  wideMq: WIDE_MQ,
  isInHost,
  openExternalUrl,
  onAfterChange({ restoreLetterScroll }) {
    if (state.viewMode === 'overview') {
      renderer.renderOverview();
      if (restoreLetterScroll) {
        const scroller = $('overview-scroll');
        if (scroller && state.overviewScrollTop > 0) {
          scroller.scrollTop = state.overviewScrollTop;
        }
      }
      return;
    }
    const { item } = store.getActiveDecision();
    if (!item) return;
    renderer.renderDecisionLetter(item);
    if (restoreLetterScroll) {
      const scroller = $('letter-scroll');
      if (scroller && state.letterScrollTop > 0) {
        scroller.scrollTop = state.letterScrollTop;
      }
    }
  },
});

const renderer = createRenderer({
  $,
  store,
  api,
  isInHost,
  callbacks: {
    onSelectScope(scope, lead) {
      store.setScope(scope, lead);
      closeAllPopovers();
      quickLook.closePreview({ rerender: false });
      fetchDecisions();
      if (state.viewMode === 'overview') {
        fetchOverview();
      }
    },
    async onUnsnoozeAll() {
      closeAllPopovers();
      await unsnoozeAll();
    },
    async onUnsnoozeOne(key) {
      closeAllPopovers();
      await unsnoozeOne(key);
    },
    async onCopyPanelUrl(copyBtn) {
      const targetUrl = state.panelUrl || window.location.href;
      const ok = await copyTextQuietly(targetUrl);
      const status = copyBtn.querySelector('#copy-url-status');
      if (status) status.textContent = ok ? '已复制' : '复制失败';
      setTimeout(() => closeAllPopovers(), 700);
    },
    getThemePreference,
    onCycleTheme: cycleStandaloneTheme,
    async onCheckUpdate() {
      await checkForUpdatesManual();
    },
    async onApplyUpdate() {
      await applyPanelUpdate();
    },
    onJumpToDecision(key) {
      jumpToDecision(key);
      closeAllPopovers();
    },
    onFocusConversation(entry) {
      closeAllPopovers();
      focusConversation(entry);
    },
    async onReleaseInFlight(key) {
      closeAllPopovers();
      await releaseInFlight(key);
    },
    onClosePreviewSilent() {
      quickLook.closePreview({ rerender: false });
    },
    onSyncPreviewForDecision(item) {
      quickLook.syncPreviewForDecision(item);
    },
    onOpenExternalUrl: openExternalUrl,
    onOpenEvidence(item, idx) {
      quickLook.openEvidence(item, idx);
    },
    onToggleOption(item, label, opts) {
      toggleOption(item, label, opts);
    },
    onQuickSendOption(item, label) {
      quickSendOption(item, label);
    },
    onOpenOverview(opts) {
      enterOverview(opts);
    },
    onJumpToInstanceTriage(inst) {
      if (!inst) return;
      closeAllPopovers();
      quickLook.closePreview({ rerender: false });
      if (inst.isCurrent) {
        store.setScope('current', '');
      } else {
        store.setScope('lead', inst.name);
      }
      store.setViewMode('triage');
      fetchDecisions();
    },
    onToggleSummary(sumKey) {
      store.toggleSummaryExpanded(sumKey);
      renderer.renderOverview();
    },
    onToggleEvents(leadName) {
      store.toggleEventsExpanded(leadName);
      renderer.renderOverview();
    },
    onOpenOverviewReport(opts) {
      quickLook.openReport(opts);
    },
  },
});

const sse = api.createSseController({
  onUpdated(payload) {
    // Invalidate report cache on filesystem updates so updated reports always re-fetch.
    if (!payload?.reason || payload.reason === 'fs') {
      store.invalidateReportCache();
      quickLook.refreshActiveReportIfOpen();
    }
    fetchDecisions({ silent: true });
    if (state.viewMode === 'overview') {
      fetchOverview({ silent: true });
    }
  },
  onUpdateAvailable(payload) {
    if (!payload || typeof payload !== 'object') return;
    store.applyUpdateStatus(payload);
    renderer.renderTopbar();
    if (!$('scope-menu').classList.contains('hidden')) {
      renderer.renderScopeMenu();
    }
    if (payload.restarting) {
      store.setUpdateBusy(true, 'restarting');
      renderer.showInfoToast('更新完成，正在热重启面板…', 0);
      pollHealthAndReload(null);
    }
  },
});

// ---------- Panel One-Click Hot Update ----------
function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function checkUpdateStatusSilent() {
  if (initialUpdateChecked) return;
  initialUpdateChecked = true;
  try {
    const data = await api.fetchUpdateStatus({ force: false });
    store.applyUpdateStatus(data);
    renderer.renderTopbar();
    if (!$('scope-menu').classList.contains('hidden')) {
      renderer.renderScopeMenu();
    }
  } catch {
    // Silently ignore background update check failures; never disturb the user.
  }
}

async function checkForUpdatesManual() {
  if (state.updateBusy) return;
  store.setUpdateBusy(true, 'checking');
  if (!$('scope-menu').classList.contains('hidden')) {
    renderer.renderScopeMenu();
  }
  try {
    const data = await api.fetchUpdateStatus({ force: true });
    store.applyUpdateStatus(data);
    store.setUpdateBusy(false, 'idle');
    renderer.renderTopbar();
    closeAllPopovers();

    if (store.hasAvailableUpdate()) {
      const msg = store.isDriftOnlyUpdate()
        ? '检测到本地代码已更新，可在左上角菜单一键同步插件'
        : `发现新版本${data.remoteVersion ? ` v${data.remoteVersion}` : ''}，可在左上角菜单一键更新`;
      renderer.showInfoToast(msg, 5000);
    } else if (data.status === 'off' || data.mode === 'off') {
      renderer.showInfoToast('自动更新检查已关闭');
    } else if (data.status === 'skipped_dirty') {
      renderer.showErrorToast('工作区有未提交改动，暂无法自动更新', null);
    } else if (data.status === 'offline') {
      renderer.showInfoToast('无法连接远程仓库，请稍后再试');
    } else if (data.status === 'skipped_no_meta') {
      renderer.showInfoToast('未找到安装元信息，请先运行 install.sh');
    } else {
      const ver = data.installedVersion || data.localVersion;
      renderer.showInfoToast(ver ? `当前已是最新版本 (v${ver})` : '当前已是最新版本');
    }
  } catch (err) {
    store.setUpdateBusy(false, 'idle');
    closeAllPopovers();
    renderer.showErrorToast(`检查更新失败：${err.message || err}`, null);
  }
}

async function pollHealthAndReload(prevPid) {
  if (hotRestartPolling) return;
  hotRestartPolling = true;
  const deadline = Date.now() + HOT_RESTART_POLL_TIMEOUT_MS;
  let sawDisconnect = false;

  // Give the server restart callback time to begin shutting down cleanly.
  await sleep(500);

  try {
    while (Date.now() < deadline) {
      try {
        const health = await api.checkHealth();
        const pidChanged = Boolean(prevPid && health?.pid && health.pid !== prevPid);
        if (sawDisconnect || pidChanged || Date.now() >= deadline - 6500) {
          window.location.reload();
          return;
        }
      } catch {
        sawDisconnect = true;
      }
      await sleep(HOT_RESTART_POLL_INTERVAL_MS);
    }
    store.setUpdateBusy(false, 'idle');
    renderer.showInfoToast('更新已完成，请刷新页面或重新打开面板查看新版本', 7000);
  } finally {
    hotRestartPolling = false;
  }
}

async function applyPanelUpdate() {
  if (state.updateBusy) return;
  closeAllPopovers();
  renderer.hideErrorToast();

  const isDriftOnly = store.isDriftOnlyUpdate();
  store.setUpdateBusy(true, 'applying');
  renderer.renderTopbar();
  renderer.showInfoToast(isDriftOnly ? '正在同步插件…' : '正在拉取更新并同步插件…', 0);

  let prevPid = null;
  try {
    const h = await api.checkHealth();
    prevPid = h?.pid || null;
  } catch {
    prevPid = null;
  }

  try {
    const res = await api.applyUpdate();
    store.applyUpdateStatus({
      available: false,
      driftDetected: false,
      status: res.status || 'updated',
      installedVersion: res.toVersion || state.updateStatus?.installedVersion || '',
      localVersion: res.toVersion || state.updateStatus?.localVersion || '',
      restarting: Boolean(res.restartRecommended),
    });

    if (res.restartRecommended) {
      store.setUpdateBusy(true, 'restarting');
      renderer.renderTopbar();
      renderer.showInfoToast('更新完成，正在热重启面板…', 0);
      await pollHealthAndReload(prevPid);
      return;
    }

    store.setUpdateBusy(false, 'idle');
    renderer.renderTopbar();
    renderer.showInfoToast('当前已是最新版本');
  } catch (err) {
    store.setUpdateBusy(false, 'idle');
    renderer.hideInfoToast();
    renderer.renderTopbar();
    renderer.showErrorToast(err.message || '更新失败，请稍后重试', null);
  }
}

// ---------- Data Sync ----------
async function fetchDecisions({ silent = false } = {}) {
  try {
    const data = await api.fetchDecisions({
      scope: state.scope,
      selectedLead: state.selectedLead,
    });
    store.applyServerDecisions(data);
    sse.connect();
    renderer.renderAll();
    if (!initialUpdateChecked) {
      checkUpdateStatusSilent();
    }
  } catch (err) {
    if (!silent) {
      renderer.showErrorToast(`加载失败：${err.message || err}`, null);
    }
  }
}

async function fetchOverview({ silent = false } = {}) {
  const reqId = ++overviewRequestSeq;
  try {
    const data = await api.fetchOverview({
      scope: state.scope,
      selectedLead: state.selectedLead,
    });
    if (reqId !== overviewRequestSeq) return;
    store.applyServerOverview(data);
    renderer.renderTopbar();
    if (state.viewMode === 'overview') {
      renderer.renderOverview();
    }
  } catch (err) {
    if (!silent) {
      renderer.showErrorToast(`加载在途总览失败：${err.message || err}`, null);
    }
  }
}

// ---------- Decision Actions & 5s Real Undo ----------
function toggleOption(item, optionLabel, { focusInput = false } = {}) {
  const draft = store.getDraft(item.key);
  draft.selectedOption = draft.selectedOption === optionLabel ? '' : optionLabel;
  renderer.renderComposer(item);
  if (focusInput) {
    $('composer-input').focus();
  }
}

function animateQueueStep(fn) {
  const triage = $('triage-view');
  state.isTransitioning = true;
  triage.classList.add('is-transitioning');
  setTimeout(() => {
    try {
      fn();
    } finally {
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

  closeAllPopovers();
  const hadWidePreview = Boolean(WIDE_MQ.matches && state.preview && state.preview.source === 'triage');
  if (!hadWidePreview && state.preview && state.preview.decisionKey === item.key) {
    quickLook.closePreview({ rerender: false });
  }
  renderer.hideErrorToast();

  const queued = store.enqueuePendingUndo(item, {
    selectedOption: cleanOption,
    note: cleanNote,
    undoWindowMs: UNDO_WINDOW_MS,
  });
  if (!queued) return;

  const { entry, nextActiveKey } = queued;
  entry.timerId = setTimeout(() => {
    commitDecision(entry);
  }, UNDO_WINDOW_MS);

  animateQueueStep(() => {
    state.activeKey = nextActiveKey;
    if (hadWidePreview) {
      const { item: nextItem } = store.getActiveDecision();
      quickLook.syncPreviewForDecision(nextItem);
    }
    renderer.renderAll();
  });
}

function submitCurrentDecision() {
  if (state.isTransitioning) return;
  const { item } = store.getActiveDecision();
  if (!item) return;
  const draft = store.getDraft(item.key);
  submitDecisionPayload(item, {
    selectedOption: draft.selectedOption,
    note: draft.note,
  });
}

function quickSendOption(item, optionLabel) {
  if (state.isTransitioning || !item || !optionLabel) return;
  const draft = store.getDraft(item.key);
  submitDecisionPayload(item, {
    selectedOption: optionLabel,
    note: draft.note,
  });
}

function undoLatestDecision() {
  const entry = store.popLatestPendingUndo();
  if (!entry) return;
  clearTimeout(entry.timerId);
  if (state.viewMode === 'overview') {
    quickLook.closePreview({ rerender: false });
    store.setViewMode('triage');
  }
  renderer.renderAll();
}

async function commitDecision(entry) {
  store.beginCommitUndo(entry);
  renderer.renderTopbar();
  renderer.renderUndoBar();
  if (state.viewMode === 'triage' && !store.getActiveDecision().item) {
    renderer.renderEmptyState();
  }

  try {
    const res = await api.submitDecision(entry);
    if (res && typeof res.delivery === 'string' && res.delivery) {
      store.setLocalInFlightDelivery(entry.key, res.delivery);
      if (!$('inflight-popover').classList.contains('hidden')) {
        renderer.renderInflightPopover();
      }
    }
    setTimeout(() => {
      fetchDecisions({ silent: true });
      if (state.viewMode === 'overview') fetchOverview({ silent: true });
    }, 1200);
  } catch (err) {
    store.rollbackCommitFailure(entry, `发送失败（${entry.item.title}）：${err.message || err}`);
    renderer.showErrorToast(state.lastError.message, entry);
    renderer.renderAll();
  }
}

function flushPendingUndosOnUnload() {
  if (state.pendingUndos.length === 0) return;
  const pending = state.pendingUndos.splice(0, state.pendingUndos.length);
  for (const entry of pending) {
    clearTimeout(entry.timerId);
    try {
      api.submitDecision(entry, { keepalive: true }).catch(() => {});
    } catch {
      // Best-effort keepalive flush on page unload.
    }
  }
}

window.addEventListener('pagehide', flushPendingUndosOnUnload);

// ---------- Snooze / Unsnooze / Release In-Flight ----------
async function snoozeCurrent(duration) {
  if (state.isTransitioning) return;
  const { list, index, item } = store.getActiveDecision();
  if (!item) return;
  closeAllPopovers();

  const nextItem = list[index + 1] || list[index - 1] || null;
  const hadWidePreview = Boolean(WIDE_MQ.matches && state.preview && state.preview.source === 'triage');
  try {
    await api.snoozeDecision({
      leadName: item.leadName,
      decisionId: item.decisionId,
      key: item.key,
      duration,
    });
    if (!hadWidePreview && state.preview && state.preview.decisionKey === item.key) {
      quickLook.closePreview({ rerender: false });
    }
    animateQueueStep(() => {
      state.activeKey = nextItem ? nextItem.key : null;
      if (hadWidePreview) {
        quickLook.syncPreviewForDecision(nextItem);
      }
      fetchDecisions({ silent: true });
    });
  } catch (err) {
    renderer.showErrorToast(`延后失败：${err.message || err}`, null);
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
    await fetchDecisions({ silent: true });
    if (state.viewMode === 'overview') await fetchOverview({ silent: true });
  } catch (err) {
    renderer.showErrorToast(`恢复失败：${err.message || err}`, null);
  }
}

async function unsnoozeOne(key) {
  try {
    await api.unsnoozeDecision({ key });
    state.activeKey = key;
    if (state.viewMode === 'overview') {
      store.setViewMode('triage');
    }
    await fetchDecisions({ silent: true });
    if (state.viewMode === 'overview') await fetchOverview({ silent: true });
  } catch (err) {
    renderer.showErrorToast(`恢复失败：${err.message || err}`, null);
  }
}

async function releaseInFlight(key) {
  try {
    await api.clearPendingAck({ key });
    state.localInFlight.delete(key);
    state.activeKey = key;
    await fetchDecisions({ silent: true });
    if (state.viewMode === 'overview') await fetchOverview({ silent: true });
  } catch (err) {
    renderer.showErrorToast(`放回失败：${err.message || err}`, null);
  }
}

// ---------- Navigation ----------
function jumpToDecision(key) {
  if (!key || key === state.activeKey) return;
  state.activeKey = key;
  const { item } = store.getActiveDecision();
  if (state.preview && state.preview.source === 'triage') {
    quickLook.syncPreviewForDecision(item);
  }
  renderer.renderAll();
}

function stepDecision(delta) {
  const { list, index } = store.getActiveDecision();
  if (list.length <= 1) return;
  const nextIdx = index + delta;
  if (nextIdx < 0 || nextIdx >= list.length) return;
  jumpToDecision(list[nextIdx].key);
}

// ---------- DOM Event Wiring ----------
$('scope-btn').addEventListener('click', (e) => {
  e.stopPropagation();
  const menu = $('scope-menu');
  const willOpen = menu.classList.contains('hidden');
  closeAllPopovers();
  if (willOpen) {
    renderer.renderScopeMenu();
    menu.classList.remove('hidden');
    $('scope-btn').setAttribute('aria-expanded', 'true');
    if (e.detail === 0) focusPopoverItem('scope-menu');
  }
});

$('tab-triage')?.addEventListener('click', () => {
  if (state.viewMode !== 'triage') exitOverview();
});
$('tab-overview')?.addEventListener('click', () => {
  if (state.viewMode !== 'overview') enterOverview();
});
$('view-tabs')?.addEventListener('keydown', (e) => {
  if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
    e.preventDefault();
    if (state.viewMode === 'triage') {
      enterOverview();
      $('tab-overview')?.focus();
    } else {
      exitOverview();
      $('tab-triage')?.focus();
    }
  }
});

$('queue-btn')?.addEventListener('click', (e) => {
  e.stopPropagation();
  const pop = $('queue-popover');
  const willOpen = pop.classList.contains('hidden');
  closeAllPopovers();
  if (willOpen) {
    renderer.renderQueuePopover();
    pop.classList.remove('hidden');
    $('queue-btn').setAttribute('aria-expanded', 'true');
    if (e.detail === 0) focusPopoverItem('queue-popover');
  }
});

$('inflight-btn').addEventListener('click', (e) => {
  e.stopPropagation();
  const pop = $('inflight-popover');
  const willOpen = pop.classList.contains('hidden');
  closeAllPopovers();
  if (willOpen) {
    renderer.renderInflightPopover();
    pop.classList.remove('hidden');
    $('inflight-btn').setAttribute('aria-expanded', 'true');
    if (e.detail === 0) focusPopoverItem('inflight-popover');
  }
});

$('btn-prev')?.addEventListener('click', () => stepDecision(-1));
$('btn-next')?.addEventListener('click', () => stepDecision(1));

$('btn-expand').addEventListener('click', () => {
  const { item } = store.getActiveDecision();
  if (!item) return;
  const draft = store.getDraft(item.key);
  draft.expanded = !draft.expanded;
  renderer.renderDecisionLetter(item);
});

$('wide-ql-close').addEventListener('click', () => quickLook.closePreview());
$('narrow-ql-close').addEventListener('click', () => quickLook.closePreview());

const composerInput = $('composer-input');
composerInput.addEventListener('compositionstart', () => {
  state.isComposing = true;
});
composerInput.addEventListener('compositionend', () => {
  state.isComposing = false;
});
composerInput.addEventListener('input', () => {
  const { item } = store.getActiveDecision();
  if (!item) return;
  const draft = store.getDraft(item.key);
  draft.note = composerInput.value;
  autoGrowTextarea(composerInput);
  renderer.updateSendButton(item);
});
composerInput.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    if (hasOpenPopover()) {
      e.preventDefault();
      e.stopPropagation();
      closeAllPopovers();
    } else if (state.preview) {
      e.preventDefault();
      e.stopPropagation();
      quickLook.closePreview();
    } else {
      e.stopPropagation();
      composerInput.blur();
    }
    return;
  }
  if (e.key === 'Enter' && !e.shiftKey) {
    if (state.isComposing || e.isComposing || e.keyCode === 229) return;
    const { item } = store.getActiveDecision();
    if (!item) return;
    const draft = store.getDraft(item.key);
    if (draft.selectedOption || draft.note.trim()) {
      e.preventDefault();
      submitCurrentDecision();
    }
  }
});

$('btn-send').addEventListener('click', submitCurrentDecision);
$('btn-undo').addEventListener('click', undoLatestDecision);

$('btn-retry').addEventListener('click', () => {
  if (!state.lastError || !state.lastError.retryEntry) return;
  const prevEntry = state.lastError.retryEntry;
  const latestDraft = state.drafts.get(prevEntry.key);
  const entry = {
    ...prevEntry,
    selectedOption: latestDraft ? latestDraft.selectedOption.trim() : prevEntry.selectedOption,
    note: latestDraft ? latestDraft.note.trim() : prevEntry.note,
  };
  renderer.hideErrorToast();
  state.drafts.delete(entry.key);
  commitDecision(entry);
});
$('btn-error-close').addEventListener('click', () => renderer.hideErrorToast());
$('btn-info-close')?.addEventListener('click', () => renderer.hideInfoToast());

$('btn-followup').addEventListener('click', (e) => {
  e.stopPropagation();
  const { item } = store.getActiveDecision();
  if (item) focusConversation(item);
});

$('btn-snooze').addEventListener('click', (e) => {
  e.stopPropagation();
  const menu = $('snooze-menu');
  const willOpen = menu.classList.contains('hidden');
  closeAllPopovers();
  if (willOpen) {
    menu.classList.remove('hidden');
    $('btn-snooze').setAttribute('aria-expanded', 'true');
    if (e.detail === 0) focusPopoverItem('snooze-menu');
  }
});

$('snooze-menu').addEventListener('click', (e) => {
  const target = e.target.closest('[data-snooze]');
  if (!target) return;
  snoozeCurrent(target.getAttribute('data-snooze'));
});

document.addEventListener('click', (e) => {
  if (!e.target.closest('.menu-anchor')) {
    closeAllPopovers();
  }
});

// ---------- Global Keyboard Flow (Non-Input Focus) ----------
function isEditableFocus() {
  const el = document.activeElement;
  if (!el) return false;
  const tag = el.tagName;
  return tag === 'TEXTAREA' || tag === 'INPUT' || tag === 'SELECT' || el.isContentEditable;
}

document.addEventListener('keydown', (e) => {
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  if (state.isComposing || e.isComposing || e.keyCode === 229) return;

  const openPopId = getOpenPopoverId();
  if (openPopId && !isEditableFocus()) {
    const items = getPopoverFocusableItems($(openPopId));
    if (items.length > 0 && (e.key === 'ArrowDown' || e.key === 'ArrowUp' || e.key === 'Home' || e.key === 'End')) {
      e.preventDefault();
      const curIdx = items.indexOf(document.activeElement);
      if (e.key === 'Home') {
        focusPopoverItem(openPopId, 0);
      } else if (e.key === 'End') {
        focusPopoverItem(openPopId, items.length - 1);
      } else if (e.key === 'ArrowDown') {
        focusPopoverItem(openPopId, curIdx === -1 ? 0 : curIdx + 1);
      } else {
        focusPopoverItem(openPopId, curIdx === -1 ? items.length - 1 : curIdx - 1);
      }
      return;
    }
  }

  if (e.key === 'Escape') {
    if (hasOpenPopover()) {
      e.preventDefault();
      closeAllPopovers(null, { restoreFocus: true });
    } else if (state.preview) {
      e.preventDefault();
      quickLook.closePreview();
    } else if (state.viewMode === 'overview') {
      e.preventDefault();
      exitOverview();
    }
    return;
  }

  if (openPopId) return;

  if (!isEditableFocus() && state.preview && state.preview.evidence.kind === 'video') {
    const container = WIDE_MQ.matches ? $('wide-ql-body') : $('narrow-ql-body');
    const video = container?.querySelector('video');
    if (video) {
      if (e.key === ' ') {
        e.preventDefault();
        if (video.paused) video.play().catch(() => {});
        else video.pause();
        return;
      }
      if (e.key === 'ArrowLeft') {
        e.preventDefault();
        video.currentTime = Math.max(0, video.currentTime - 5);
        return;
      }
      if (e.key === 'ArrowRight') {
        e.preventDefault();
        video.currentTime = Math.min(video.duration || Infinity, video.currentTime + 5);
        return;
      }
    }
  }

  if (!isEditableFocus() && state.preview && state.preview.evidence.kind === 'image') {
    if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
      const { item } = store.getActiveDecision();
      if (item) {
        const imgIndices = item.evidences
          .map((ev, i) => (ev.kind === 'image' ? i : -1))
          .filter((i) => i !== -1);
        if (imgIndices.length > 1) {
          const pos = imgIndices.indexOf(state.preview.evidenceIndex);
          const nextPos = e.key === 'ArrowRight'
            ? (pos + 1) % imgIndices.length
            : (pos - 1 + imgIndices.length) % imgIndices.length;
          e.preventDefault();
          quickLook.openEvidence(item, imgIndices[nextPos]);
          return;
        }
      }
    }
  }

  if (isEditableFocus()) return;

  const key = e.key.toLowerCase();

  if (key === 'z') {
    if (state.pendingUndos.length > 0) {
      e.preventDefault();
      undoLatestDecision();
    }
    return;
  }

  if (key === 'o') {
    e.preventDefault();
    toggleOverview();
    return;
  }

  if (state.viewMode === 'overview') return;

  const { item } = store.getActiveDecision();
  if (!item) return;

  if (key === 'j') {
    e.preventDefault();
    stepDecision(1);
  } else if (key === 'k') {
    e.preventDefault();
    stepDecision(-1);
  } else if (key === '1' || key === '2' || key === '3') {
    const idx = Number(key) - 1;
    if (item.options && item.options[idx]) {
      e.preventDefault();
      toggleOption(item, item.options[idx].label, { focusInput: false });
    }
  } else if (e.key === 'Enter') {
    const activeTag = document.activeElement?.tagName;
    if (activeTag === 'BUTTON' || activeTag === 'A') return;
    const draft = store.getDraft(item.key);
    if (draft.selectedOption || draft.note.trim()) {
      e.preventDefault();
      submitCurrentDecision();
    }
  } else if (key === 'e') {
    const reportIdx = item.evidences.findIndex((ev) => ev.kind === 'report');
    const targetIdx = reportIdx !== -1 ? reportIdx : item.evidences.length > 0 ? 0 : -1;
    if (targetIdx !== -1) {
      e.preventDefault();
      quickLook.openEvidence(item, targetIdx);
    }
  } else if (key === 'r') {
    const videoIdx = item.evidences.findIndex((ev) => ev.kind === 'video');
    const fallbackIdx = videoIdx !== -1 ? videoIdx : item.evidences.findIndex((ev) => ev.kind === 'image');
    if (fallbackIdx !== -1) {
      e.preventDefault();
      quickLook.openEvidence(item, fallbackIdx);
    }
  }
});

// ---------- Timers ----------
setInterval(() => {
  if (state.pendingUndos.length > 0) {
    renderer.renderUndoBar();
  }
}, 250);

setInterval(() => {
  if (state.viewMode === 'overview') {
    renderer.refreshOverviewTimestamps();
  } else {
    const { item } = store.getActiveDecision();
    if (item && !$('triage-view').classList.contains('hidden')) {
      renderer.renderWaitTime(item);
      renderer.renderQueueRail();
    }
  }
  if (state.nextSnoozeUntilMs && Date.now() >= state.nextSnoozeUntilMs) {
    fetchDecisions({ silent: true });
  }
}, 15_000);

document.addEventListener('visibilitychange', () => {
  if (!document.hidden) {
    fetchDecisions({ silent: true });
    if (state.viewMode === 'overview') {
      fetchOverview({ silent: true });
    }
  }
});

// ---------- Boot ----------
fetchDecisions();
