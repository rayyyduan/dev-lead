/**
 * Frontend View Renderer — Topbar, Scope Menu, In-Flight Popover, Undo & Toast Stack.
 */

import { escHtml, formatUndoSummary, formatUpdateMenuDescriptor } from './format.js';
import {
  bindPluginSlotInteractions,
  renderDrawerTabsHtml,
  renderTopbarBadgesHtml,
} from './render-plugin-slots.js';
import { renderHarnessBadgeHtml, renderRoleBadgeHtml } from './render-shared.js';
import { SLOW_CONFIRM_MS, formatThemePreferenceLabel } from './store.js';

export function createChromeRenderer({ $, store, isInHost, callbacks }) {
  const { state } = store;
  let infoToastTimer = null;

  function syncToastStackVisibility() {
    const undoHidden = $('undo-bar').classList.contains('hidden');
    const errorHidden = $('error-bar').classList.contains('hidden');
    const infoBar = $('info-bar');
    const infoHidden = !infoBar || infoBar.classList.contains('hidden');
    $('toast-stack').classList.toggle('hidden', undoHidden && errorHidden && infoHidden);
  }

  function getScopeDisplayLabel() {
    if (state.scope === 'current' && state.currentLead) return '当前实例';
    if (state.scope === 'lead' && state.selectedLead) return state.selectedLead;
    return '全部实例';
  }

  function renderTopbar() {
    $('scope-label').textContent = getScopeDisplayLabel();

    const hasUpdate = store.hasAvailableUpdate();
    const updateDot = $('scope-update-dot');
    const scopeBtn = $('scope-btn');
    if (updateDot) updateDot.classList.toggle('hidden', !hasUpdate);
    if (scopeBtn) {
      scopeBtn.title = hasUpdate
        ? store.isDriftOnlyUpdate()
          ? '本地代码已更新，打开菜单可同步插件'
          : '发现新版本，打开菜单可一键更新'
        : '切换实例范围或打开菜单';
    }

    const { list } = store.getActiveDecision();
    const count = list.length;

    if (isInHost && window.sidecar?.ui?.setTabTitle) {
      window.sidecar.ui.setTabTitle(count > 0 ? `Dev Lead · ${count}` : 'Dev Lead');
    }
    document.title = count > 0 ? `Dev Lead (${count})` : 'Dev Lead';

    const isOverview = state.viewMode === 'overview';
    const tabTriage = $('tab-triage');
    const tabOverview = $('tab-overview');
    const triageBadge = $('triage-tab-badge');
    const overviewBadge = $('overview-tab-badge');
    const alertDot = $('overview-alert-dot');

    if (tabTriage) {
      tabTriage.classList.toggle('is-active', !isOverview);
      tabTriage.setAttribute('aria-selected', !isOverview ? 'true' : 'false');
    }
    if (triageBadge) {
      triageBadge.textContent = String(count);
      triageBadge.classList.toggle('hidden', count <= 0);
    }

    if (tabOverview) {
      tabOverview.classList.toggle('is-active', isOverview);
      tabOverview.setAttribute('aria-selected', isOverview ? 'true' : 'false');
      const alertCount = state.totalAlerts || 0;
      tabOverview.title = alertCount > 0 ? `在途总览 (O) · ${alertCount} 项任务需要关注` : '在途总览 (O)';
    }
    if (overviewBadge) {
      const badgeCount = state.totalInProgress || 0;
      overviewBadge.textContent = String(badgeCount);
      overviewBadge.classList.toggle('hidden', badgeCount <= 0);
    }
    if (alertDot) alertDot.classList.toggle('hidden', !(state.totalAlerts > 0));

    const badgeSlot = $('topbar-plugin-badges');
    if (badgeSlot) {
      const html = renderTopbarBadgesHtml(state.pluginSlots?.topbarBadges || []);
      badgeSlot.innerHTML = html;
      badgeSlot.classList.toggle('hidden', !html);
    }

    const inFlightList = store.getCombinedInFlight();
    const inflightAnchor = $('inflight-anchor');
    if (inFlightList.length > 0) {
      inflightAnchor.classList.remove('hidden');
      $('inflight-count').textContent = String(inFlightList.length);
    } else {
      inflightAnchor.classList.add('hidden');
      $('inflight-popover').classList.add('hidden');
    }
  }

  function renderPluginDrawer() {
    const drawerEl = $('plugin-drawer-wrap');
    if (!drawerEl) return;
    const html = renderDrawerTabsHtml(state.pluginSlots?.drawerTabs || [], {
      activeIndex: state.pluginDrawerTabIndex,
      expanded: state.pluginDrawerExpanded,
      busyKey: state.pluginActionBusyKey,
    });
    drawerEl.innerHTML = html;
    drawerEl.classList.toggle('hidden', !html);
    if (html) {
      bindPluginSlotInteractions(drawerEl, {
        isInHost,
        onRunPluginAction: callbacks.onRunPluginAction,
        onOpenExternalUrl: callbacks.onOpenExternalUrl,
        onSelectDrawerTab: callbacks.onSelectPluginDrawerTab,
        onToggleDrawer: callbacks.onTogglePluginDrawer,
      });
    }
  }

  function createUpdateMenuButton(desc) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.id = 'btn-menu-update';
    btn.className = `menu-item${desc.highlight ? ' menu-item-update' : ''}`;
    btn.setAttribute('role', 'menuitem');
    btn.disabled = desc.disabled;

    const dotHtml = desc.highlight ? '<span class="update-menu-dot" aria-hidden="true"></span>' : '';
    const metaHtml = desc.meta ? `<span class="menu-item-meta num">${escHtml(desc.meta)}</span>` : '';
    btn.innerHTML = `<span class="menu-item-main">${dotHtml}<span class="menu-item-label">${escHtml(desc.label)}</span></span>${metaHtml}`;
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      if (desc.isAvailable) callbacks.onApplyUpdate();
      else callbacks.onCheckUpdate();
    });
    return btn;
  }

  function appendDivider(menu) {
    const div = document.createElement('div');
    div.className = 'menu-divider';
    menu.appendChild(div);
  }

  function createInstanceMenuItem({ label, active, role, harness, alertCount, pendingCount, onClick }) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = `menu-item${active ? ' is-active' : ''}`;
    btn.setAttribute('role', 'menuitem');
    const roleHtml = renderRoleBadgeHtml(role, { compact: true });
    const harnessHtml = renderHarnessBadgeHtml(harness, { compact: true });
    const alertHtml =
      alertCount > 0 ? `<span class="menu-alert-dot" title="${alertCount} 项异常提醒" aria-hidden="true"></span>` : '';
    btn.innerHTML = `<span class="menu-item-main"><span class="menu-item-label">${escHtml(label)}</span>${roleHtml}${harnessHtml}</span><span class="menu-item-right">${alertHtml}<span class="menu-item-meta num">${pendingCount}</span></span>`;
    btn.addEventListener('click', onClick);
    return btn;
  }

  function renderScopeMenu() {
    const menu = $('scope-menu');
    menu.textContent = '';

    const updateDesc = formatUpdateMenuDescriptor(state.updateStatus, {
      busy: state.updateBusy,
      phase: state.updatePhase,
    });
    if (updateDesc.isAvailable) {
      menu.appendChild(createUpdateMenuButton(updateDesc));
      appendDivider(menu);
    }

    if (state.currentLead) {
      const currInst = state.instances.find((i) => i.name === state.currentLead);
      menu.appendChild(
        createInstanceMenuItem({
          label: `当前实例（${state.currentLead}）`,
          active: state.scope === 'current',
          role: currInst?.role,
          harness: currInst?.harness,
          alertCount: currInst?.alertCount || 0,
          pendingCount: currInst ? currInst.pendingCount : 0,
          onClick: () => callbacks.onSelectScope('current', ''),
        }),
      );
    }

    menu.appendChild(
      createInstanceMenuItem({
        label: '全部实例',
        active: state.scope === 'all',
        role: null,
        harness: null,
        alertCount: state.totalAlertsAll || 0,
        pendingCount: state.totalPendingAll,
        onClick: () => callbacks.onSelectScope('all', ''),
      }),
    );

    const showPerInstance = state.instances.length > 1 || (state.instances.length === 1 && !state.currentLead);
    if (showPerInstance) {
      appendDivider(menu);
      for (const inst of state.instances) {
        menu.appendChild(
          createInstanceMenuItem({
            label: inst.name,
            active: state.scope === 'lead' && state.selectedLead === inst.name,
            role: inst.role,
            harness: inst.harness,
            alertCount: inst.alertCount || 0,
            pendingCount: inst.pendingCount,
            onClick: () => callbacks.onSelectScope('lead', inst.name),
          }),
        );
      }
    }

    appendDivider(menu);

    if (state.snoozedCount > 0) {
      const restoreBtn = document.createElement('button');
      restoreBtn.type = 'button';
      restoreBtn.className = 'menu-item';
      restoreBtn.setAttribute('role', 'menuitem');
      restoreBtn.innerHTML = `<span class="menu-item-label">恢复稍后处理</span><span class="menu-item-meta num">${state.snoozedCount}</span>`;
      restoreBtn.addEventListener('click', () => callbacks.onUnsnoozeAll());
      menu.appendChild(restoreBtn);
    }

    if (!updateDesc.isAvailable) {
      menu.appendChild(createUpdateMenuButton(updateDesc));
    }

    if (!isInHost && typeof callbacks.getThemePreference === 'function' && typeof callbacks.onCycleTheme === 'function') {
      const pref = callbacks.getThemePreference();
      const themeBtn = document.createElement('button');
      themeBtn.type = 'button';
      themeBtn.id = 'btn-theme-toggle';
      themeBtn.className = 'menu-item';
      themeBtn.setAttribute('role', 'menuitem');
      themeBtn.title = '切换外观（跟随系统 / 深色 / 浅色）';
      themeBtn.innerHTML = `<span class="menu-item-label">外观</span><span class="menu-item-meta" id="theme-mode-label">${escHtml(formatThemePreferenceLabel(pref))}</span>`;
      themeBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        const nextPref = callbacks.onCycleTheme();
        const labelEl = themeBtn.querySelector('#theme-mode-label');
        if (labelEl) labelEl.textContent = formatThemePreferenceLabel(nextPref);
      });
      menu.appendChild(themeBtn);
    }

    if (typeof callbacks.onSwitchLayoutMode === 'function') {
      const nextMode = state.layoutMode === 'mobile' ? 'desktop' : 'mobile';
      const layoutBtn = document.createElement('button');
      layoutBtn.type = 'button';
      layoutBtn.id = 'btn-layout-mode-toggle';
      layoutBtn.className = 'menu-item';
      layoutBtn.setAttribute('role', 'menuitem');
      layoutBtn.innerHTML = `<span class="menu-item-label">${nextMode === 'mobile' ? '切换手机决策台' : '切换桌面工作台'}</span><span class="menu-item-meta">${nextMode === 'mobile' ? '4区' : '三栏'}</span>`;
      layoutBtn.addEventListener('click', () => callbacks.onSwitchLayoutMode(nextMode));
      menu.appendChild(layoutBtn);
    }

    const copyBtn = document.createElement('button');
    copyBtn.type = 'button';
    copyBtn.className = 'menu-item';
    copyBtn.setAttribute('role', 'menuitem');
    copyBtn.innerHTML = `<span class="menu-item-label">复制本机 Web 地址</span><span class="menu-item-meta" id="copy-url-status"></span>`;
    copyBtn.addEventListener('click', () => callbacks.onCopyPanelUrl(copyBtn));
    menu.appendChild(copyBtn);
  }

  function renderInflightPopover() {
    const pop = $('inflight-popover');
    pop.textContent = '';
    const nowMs = Date.now();
    const inFlightList = store.getCombinedInFlight();

    const header = document.createElement('div');
    header.className = 'menu-section-title';
    header.innerHTML = `<span>等待大管家消化</span><span class="num">${inFlightList.length}</span>`;
    pop.appendChild(header);

    for (const entry of inFlightList) {
      const elapsed = nowMs - entry.sentAtMs;
      const isSlow = elapsed >= SLOW_CONFIRM_MS;
      const isInboxQueued = entry.delivery === 'inbox_queued';
      const row = document.createElement('div');
      row.className = 'inflight-row';

      const statusLabel = isInboxQueued ? '待下轮消费' : isSlow ? '确认较慢' : '处理中';
      const top = document.createElement('div');
      top.className = 'queue-row-top';
      top.innerHTML = `
        <span class="queue-row-title"><span class="queue-row-title-text">${escHtml(entry.title)}</span></span>
        <span class="queue-row-wait num${!isInboxQueued && isSlow ? ' is-overdue' : ''}">${escHtml(statusLabel)}</span>
      `;
      row.appendChild(top);

      if (isInboxQueued) {
        const hint = document.createElement('div');
        hint.className = 'inflight-delivery-hint';
        hint.textContent = '已入队 inbox 等待下轮消费';
        row.appendChild(hint);
      }

      const bottom = document.createElement('div');
      bottom.className = 'inflight-row-bottom';
      const sub = document.createElement('span');
      sub.className = 'queue-row-sub';
      sub.innerHTML = `<span>${escHtml(entry.leadName)}</span>${renderHarnessBadgeHtml(entry.harness, { compact: true })}`;
      bottom.appendChild(sub);

      const actions = document.createElement('div');
      actions.className = 'inflight-row-actions';
      if (entry.owner) {
        const viewBtn = document.createElement('button');
        viewBtn.type = 'button';
        viewBtn.className = 'inline-mini-btn';
        viewBtn.textContent = '看会话';
        viewBtn.addEventListener('click', (e) => {
          e.stopPropagation();
          callbacks.onFocusConversation(entry);
        });
        actions.appendChild(viewBtn);
      }
      if (entry.persisted) {
        const releaseBtn = document.createElement('button');
        releaseBtn.type = 'button';
        releaseBtn.className = 'inline-mini-btn';
        releaseBtn.textContent = '放回队列';
        releaseBtn.addEventListener('click', (e) => {
          e.stopPropagation();
          callbacks.onReleaseInFlight(entry.key);
        });
        actions.appendChild(releaseBtn);
      }
      bottom.appendChild(actions);
      row.appendChild(bottom);
      pop.appendChild(row);
    }
  }

  function renderUndoBar() {
    const bar = $('undo-bar');
    if (state.pendingUndos.length === 0) {
      bar.classList.add('hidden');
      syncToastStackVisibility();
      return;
    }
    const latest = state.pendingUndos[state.pendingUndos.length - 1];
    const secs = Math.max(1, Math.ceil((latest.expiresAt - Date.now()) / 1000));
    const text = formatUndoSummary(state.pendingUndos);
    const undoTextEl = $('undo-text');
    if (undoTextEl.textContent !== text) undoTextEl.textContent = text;
    const countdownEl = $('undo-countdown');
    const countdownText = `${secs}s`;
    if (countdownEl.textContent !== countdownText) countdownEl.textContent = countdownText;
    bar.classList.remove('hidden');
    syncToastStackVisibility();
  }

  function hideInfoToast() {
    if (infoToastTimer) {
      clearTimeout(infoToastTimer);
      infoToastTimer = null;
    }
    $('info-bar')?.classList.add('hidden');
    syncToastStackVisibility();
  }

  function showInfoToast(message, durationMs = 4500) {
    const bar = $('info-bar');
    const textEl = $('info-text');
    if (!bar || !textEl) return;
    textEl.textContent = message;
    bar.classList.remove('hidden');
    syncToastStackVisibility();
    if (infoToastTimer) clearTimeout(infoToastTimer);
    if (durationMs > 0) {
      infoToastTimer = setTimeout(() => {
        infoToastTimer = null;
        hideInfoToast();
      }, durationMs);
    }
  }

  function showErrorToast(message, retryEntry, { showReload = false, reloadLabel = '刷新恢复' } = {}) {
    state.lastError = { message, retryEntry };
    $('error-text').textContent = message;
    $('btn-retry').classList.toggle('hidden', !retryEntry);
    const reloadBtn = $('btn-reload');
    if (reloadBtn) {
      reloadBtn.textContent = reloadLabel;
      reloadBtn.classList.toggle('hidden', !showReload);
    }
    $('error-bar').classList.remove('hidden');
    syncToastStackVisibility();
  }

  function hideErrorToast() {
    state.lastError = null;
    $('btn-reload')?.classList.add('hidden');
    $('error-bar').classList.add('hidden');
    syncToastStackVisibility();
  }

  return {
    renderTopbar,
    renderPluginDrawer,
    renderScopeMenu,
    renderInflightPopover,
    renderUndoBar,
    showInfoToast,
    hideInfoToast,
    showErrorToast,
    hideErrorToast,
  };
}
