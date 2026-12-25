/**
 * Frontend One-Click Update Controller — Silent/manual status checks,
 * supervised hot-restart health polling, and standalone manual-restart feedback.
 */

const HOT_RESTART_POLL_TIMEOUT_MS = 10_000;
const HOT_RESTART_POLL_INTERVAL_MS = 400;

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

export function createUpdateController({ $, store, api, renderer, closeAllPopovers }) {
  const { state } = store;
  let initialUpdateChecked = false;
  let hotRestartPolling = false;

  async function checkUpdateStatusSilent() {
    if (initialUpdateChecked) return;
    initialUpdateChecked = true;
    try {
      const data = await api.fetchUpdateStatus({ force: false });
      store.applyUpdateStatus(data);
      renderer.renderTopbar();
      if (!$('scope-menu').classList.contains('hidden')) renderer.renderScopeMenu();
    } catch {
      // Silently ignore background check failures.
    }
  }

  async function checkForUpdatesManual() {
    if (state.updateBusy) return;
    store.setUpdateBusy(true, 'checking');
    if (!$('scope-menu').classList.contains('hidden')) renderer.renderScopeMenu();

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
      const willHotRestart = Boolean(res.restarting || (res.restartRecommended && !res.manualRestartRequired));
      store.applyUpdateStatus({
        available: false,
        driftDetected: false,
        status: res.status || 'updated',
        installedVersion: res.toVersion || state.updateStatus?.installedVersion || '',
        localVersion: res.toVersion || state.updateStatus?.localVersion || '',
        restarting: willHotRestart,
      });

      if (willHotRestart) {
        store.setUpdateBusy(true, 'restarting');
        renderer.renderTopbar();
        renderer.showInfoToast('更新完成，正在热重启面板…', 0);
        await pollHealthAndReload(prevPid);
        return;
      }

      store.setUpdateBusy(false, 'idle');
      renderer.renderTopbar();
      if (res.manualRestartRequired) {
        renderer.showInfoToast('更新已完成！独立模式下请手动重启 dev-lead-panel.sh 加载新版本', 7000);
      } else {
        renderer.showInfoToast('当前已是最新版本');
      }
    } catch (err) {
      store.setUpdateBusy(false, 'idle');
      renderer.hideInfoToast();
      renderer.renderTopbar();
      renderer.showErrorToast(err.message || '更新失败，请稍后重试', null);
    }
  }

  function handleSseUpdateEvent(payload) {
    if (!payload || typeof payload !== 'object') return;
    store.applyUpdateStatus(payload);
    renderer.renderTopbar();
    if (!$('scope-menu').classList.contains('hidden')) renderer.renderScopeMenu();
    if (payload.restarting) {
      store.setUpdateBusy(true, 'restarting');
      renderer.showInfoToast('更新完成，正在热重启面板…', 0);
      pollHealthAndReload(null);
    }
  }

  return {
    isInitiallyChecked: () => initialUpdateChecked,
    checkUpdateStatusSilent,
    checkForUpdatesManual,
    applyPanelUpdate,
    handleSseUpdateEvent,
  };
}
