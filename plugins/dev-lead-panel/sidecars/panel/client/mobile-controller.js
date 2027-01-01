/**
 * Mobile PWA Controller — Responsive mode switching (<720px or ?view=mobile),
 * weak-network idempotent decision submission, 5s server undo, and report preview sheet.
 */

import { makeIdempotentRequestId, resolveLayoutMode, submitWithIdempotentRetry } from './mobile-model.js';
import { UNDO_WINDOW_MS } from './store.js';

const LAYOUT_PREF_KEY = 'dev-lead-panel:layout-pref';

function readQueryViewParam() {
  try {
    return new URLSearchParams(window.location.search || '').get('view') || '';
  } catch {
    return '';
  }
}

export function createMobileController({
  store,
  api,
  getRenderer,
  popovers,
  isInHost,
  localStorageRef,
  fetchDecisions,
  fetchOverview,
  isBooted = () => true,
  onUnauthorized = null,
}) {
  const { state } = store;

  function loadPref() {
    try {
      const val = localStorageRef?.getItem(LAYOUT_PREF_KEY) || '';
      return val === 'mobile' || val === 'desktop' ? val : '';
    } catch {
      return '';
    }
  }

  function savePref(pref) {
    try {
      if (!localStorageRef) return;
      if (pref === 'mobile' || pref === 'desktop') localStorageRef.setItem(LAYOUT_PREF_KEY, pref);
      else localStorageRef.removeItem(LAYOUT_PREF_KEY);
    } catch {
      // Ignore storage errors.
    }
  }

  store.setLayoutPreference(loadPref());

  function syncLayoutMode({ rerender = false } = {}) {
    const next = resolveLayoutMode({
      queryView: readQueryViewParam(),
      userPreference: state.layoutPreference,
      viewportWidth: window.innerWidth || 1440,
      isInHost,
    });
    const changed = state.layoutMode !== next;
    store.setLayoutMode(next);
    if (rerender && changed && isBooted()) {
      getRenderer().renderAll();
      if (next === 'mobile') fetchOverview({ silent: true });
    }
    return next;
  }

  function switchLayoutMode(mode) {
    const clean = mode === 'mobile' ? 'mobile' : 'desktop';
    popovers.closeAllPopovers();
    store.setLayoutPreference(clean);
    savePref(clean);
    store.setLayoutMode(clean);
    try {
      const u = new URL(window.location.href);
      u.searchParams.set('view', clean);
      window.history.replaceState(null, '', `${u.pathname}${u.search}${u.hash}`);
    } catch {
      // Ignore history API restrictions.
    }
    if (isBooted()) getRenderer().renderAll();
    if (clean === 'mobile') fetchOverview({ silent: true });
  }

  async function submitDecision(item, selectedOption, { requestId = '' } = {}) {
    if (!item || !selectedOption) return;
    const reqId = requestId || makeIdempotentRequestId();
    const entry = {
      key: item.key,
      item,
      selectedOption,
      note: '',
      requestId: reqId,
      undoWindowMs: UNDO_WINDOW_MS,
    };
    store.upsertMobileReceipt(item.key, {
      item,
      selectedOption,
      requestId: reqId,
      deliveryState: 'queued',
      undoUntilMs: Date.now() + UNDO_WINDOW_MS,
      retrying: false,
      attempt: 1,
      error: '',
    });
    getRenderer().renderAll();

    try {
      const out = await submitWithIdempotentRetry((payload) => api.submitDecision(payload), entry, {
        maxAttempts: 3,
        retryDelayMs: 350,
        onAttempt(attempt) {
          if (attempt > 1) {
            store.upsertMobileReceipt(item.key, { retrying: true, attempt, error: '' });
            getRenderer().renderMobileView();
          }
        },
      });
      const res = out.response || {};
      store.upsertMobileReceipt(item.key, {
        deliveryId: res.deliveryId || '',
        requestId: res.requestId || reqId,
        deliveryState: res.deliveryState || (res.delivery === 'inbox_queued' ? 'queued' : 'applied'),
        undoUntilMs: typeof res.undoUntilMs === 'number' ? res.undoUntilMs : Date.now() + UNDO_WINDOW_MS,
        retrying: false,
        error: '',
      });
      getRenderer().renderAll();
      fetchDecisions({ silent: true });
      fetchOverview({ silent: true });
    } catch (err) {
      store.upsertMobileReceipt(item.key, {
        deliveryState: 'failed',
        retrying: false,
        error: err?.message || String(err),
      });
      getRenderer().renderAll();
      if (err?.status === 401) onUnauthorized?.(err);
    }
  }

  async function retryReceipt(receipt) {
    if (!receipt?.item) return;
    await submitDecision(receipt.item, receipt.selectedOption, { requestId: receipt.requestId });
  }

  async function undoDecision(receipt) {
    if (!receipt) return;
    try {
      await api.undoDecision({
        deliveryId: receipt.deliveryId || '',
        leadName: receipt.item?.leadName || '',
        decisionId: receipt.item?.decisionId || '',
        key: receipt.key || '',
        reason: 'mobile_user_undo',
      });
      store.removeMobileReceipt(receipt.key);
      await fetchDecisions({ silent: true });
      await fetchOverview({ silent: true });
      getRenderer().renderAll();
    } catch (err) {
      store.upsertMobileReceipt(receipt.key, { error: `撤回失败：${err?.message || err}` });
      getRenderer().renderMobileView();
      if (err?.status === 401) onUnauthorized?.(err);
    }
  }

  async function openReport({ leadName, title, reportFile, summaryFile } = {}) {
    const targetPath = reportFile || summaryFile || '';
    if (!leadName || !targetPath) return;
    state.mobileReportPreview = { title: title || targetPath, loading: true, content: '', error: '' };
    getRenderer().renderMobileView();
    try {
      const text = await api.fetchTextFile(api.buildFileUrl(leadName, targetPath));
      state.mobileReportPreview = { title: title || targetPath, loading: false, content: text, error: '' };
    } catch (err) {
      if (err?.status === 401) {
        state.mobileReportPreview = { title: title || targetPath, loading: false, content: '', error: '面板服务已重载，请点击刷新恢复连接' };
        getRenderer().renderMobileView();
        onUnauthorized?.(err);
        return;
      }
      if (summaryFile && summaryFile !== targetPath) {
        try {
          const text = await api.fetchTextFile(api.buildFileUrl(leadName, summaryFile));
          state.mobileReportPreview = { title: title || summaryFile, loading: false, content: text, error: '' };
          getRenderer().renderMobileView();
          return;
        } catch (fallbackErr) {
          if (fallbackErr?.status === 401) {
            state.mobileReportPreview = { title: title || summaryFile, loading: false, content: '', error: '面板服务已重载，请点击刷新恢复连接' };
            getRenderer().renderMobileView();
            onUnauthorized?.(fallbackErr);
            return;
          }
        }
      }
      state.mobileReportPreview = {
        title: title || targetPath,
        loading: false,
        content: '',
        error: `详报读取失败：${err?.message || err}`,
      };
    }
    getRenderer().renderMobileView();
  }

  function closeReport() {
    state.mobileReportPreview = null;
    getRenderer().renderMobileView();
  }

  function openSubtree(rootId) {
    state.mobileSubtreeRootId = String(rootId || '').trim();
    getRenderer().renderMobileView();
  }

  function closeSubtree() {
    state.mobileSubtreeRootId = '';
    getRenderer().renderMobileView();
  }

  function tickReceipts() {
    if (state.layoutMode !== 'mobile' || state.mobileReceipts.size === 0) return;
    const now = Date.now();
    for (const r of state.mobileReceipts.values()) {
      if (r.undoUntilMs && r.undoUntilMs + 1000 >= now) {
        getRenderer().renderMobileView();
        return;
      }
    }
  }

  function bindViewportListeners() {
    const mq = window.matchMedia?.('(max-width: 719px)');
    mq?.addEventListener?.('change', () => syncLayoutMode({ rerender: true }));
    window.addEventListener('resize', () => syncLayoutMode({ rerender: true }));
  }

  const callbacks = {
    onSwitchLayoutMode: switchLayoutMode,
    onMobileSubmitDecision: submitDecision,
    onMobileUndoDecision: undoDecision,
    onMobileRetryReceipt: retryReceipt,
    onMobileOpenReport: openReport,
    onMobileCloseReport: closeReport,
    onMobileOpenSubtree: openSubtree,
    onMobileCloseSubtree: closeSubtree,
  };

  syncLayoutMode({ rerender: false });
  return {
    syncLayoutMode, switchLayoutMode, submitDecision, retryReceipt, undoDecision,
    openReport, closeReport, tickReceipts, bindViewportListeners, callbacks,
  };
}
