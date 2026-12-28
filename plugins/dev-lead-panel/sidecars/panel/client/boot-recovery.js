/**
 * Frontend Boot & Reload Recovery Controller — Tracks first-frame boot completion,
 * Sidecar server PID changes, silent credential refresh on 401, and non-silent
 * recovery banners so Sidecar restarts or initial errors never leave a blank panel.
 */

export const RELOAD_REQUIRED_MESSAGE = '面板服务已重载，请点击刷新恢复连接';

export function isUnauthorizedError(err) {
  return Boolean(err && Number(err.status) === 401);
}

export function createBootRecovery({
  api,
  renderer,
  windowRef = typeof window !== 'undefined' ? window : null,
  onReload = null,
} = {}) {
  let loadedOnce = false;
  let connectedServerPid = null;
  let credentialRefreshInFlight = null;

  function reloadPanel() {
    if (typeof onReload === 'function') {
      onReload();
      return;
    }
    windowRef?.location?.reload?.();
  }

  function markBooted() {
    loadedOnce = true;
    windowRef?.__DEV_LEAD_PANEL_MARK_BOOTED__?.();
  }

  function showBootError(title, detail, opts) {
    if (typeof windowRef?.__DEV_LEAD_PANEL_SHOW_BOOT_ERROR__ === 'function') {
      windowRef.__DEV_LEAD_PANEL_SHOW_BOOT_ERROR__(title, detail, opts);
      return true;
    }
    return false;
  }

  function showReloadRequired({ message = RELOAD_REQUIRED_MESSAGE } = {}) {
    if (!loadedOnce) {
      const rendered = showBootError('面板服务已重载', message, { reloadLabel: '刷新恢复' });
      if (rendered) return;
    }
    renderer?.showErrorToast?.(message, null, { showReload: true, reloadLabel: '刷新恢复' });
  }

  async function runWithAuthRecovery(fn, { allowRefresh = true } = {}) {
    try {
      return await fn();
    } catch (err) {
      if (!allowRefresh || !isUnauthorizedError(err) || typeof api?.tryRefreshCredentials !== 'function') {
        throw err;
      }
      if (!credentialRefreshInFlight) {
        credentialRefreshInFlight = Promise.resolve()
          .then(() => api.tryRefreshCredentials())
          .catch(() => false)
          .finally(() => {
            credentialRefreshInFlight = null;
          });
      }
      const refreshed = await credentialRefreshInFlight;
      if (!refreshed) {
        throw err;
      }
      return await fn();
    }
  }

  function handleLoadError(err, { silent = false, prefix = '加载失败', onRetry = null } = {}) {
    if (isUnauthorizedError(err)) {
      showReloadRequired();
      return 'unauthorized';
    }
    const detail = err?.message || String(err || '未知错误');
    if (!loadedOnce) {
      const retryFn =
        typeof onRetry === 'function'
          ? () => {
              windowRef?.__DEV_LEAD_PANEL_SET_BOOT_LOADING__?.('正在重新加载面板…');
              onRetry();
            }
          : null;
      const rendered = showBootError(prefix, detail, { onRetry: retryFn, reloadLabel: '重新加载' });
      if (!rendered) {
        renderer?.showErrorToast?.(`${prefix}：${detail}`, null, { showReload: true, reloadLabel: '重新加载' });
      }
      return 'boot_error';
    }
    if (!silent) {
      renderer?.showErrorToast?.(`${prefix}：${detail}`, null);
      return 'toast';
    }
    return 'silent';
  }

  function handleActionError(prefix, err, { silent = false } = {}) {
    if (isUnauthorizedError(err)) {
      showReloadRequired();
      return 'unauthorized';
    }
    if (!silent) {
      renderer?.showErrorToast?.(`${prefix}：${err?.message || err}`, null);
      return 'toast';
    }
    return 'silent';
  }

  function recordServerPid(nextPid, { onPidChanged = null, source = 'sse' } = {}) {
    if (typeof nextPid !== 'number' || !Number.isFinite(nextPid) || nextPid <= 0) {
      return false;
    }
    const prevPid = connectedServerPid;
    connectedServerPid = nextPid;
    if (prevPid !== null && prevPid !== nextPid) {
      if (typeof onPidChanged === 'function') {
        onPidChanged({ prevPid, nextPid, source });
      }
      return true;
    }
    return false;
  }

  function handleSseConnected(payload, { onPidChanged = null } = {}) {
    return recordServerPid(payload?.pid, { onPidChanged, source: 'sse' });
  }

  function handleServerRestart(info, { onPidChanged = null } = {}) {
    return recordServerPid(info?.nextPid, { onPidChanged, source: info?.source || 'health' });
  }

  return {
    hasLoadedOnce: () => loadedOnce,
    getConnectedServerPid: () => connectedServerPid,
    isUnauthorizedError,
    reloadPanel,
    markBooted,
    showReloadRequired,
    runWithAuthRecovery,
    handleLoadError,
    handleActionError,
    handleSseConnected,
    handleServerRestart,
  };
}
