/**
 * Frontend View Rendering Layer — Topbar segmented navigation, wide Queue Rail,
 * narrow Queue Strip + popovers, decision letter with visual evidence cards,
 * scannable vertical option rows with one-click recommended send, Watchdog
 * health radar overview + collapsible audit log, and reassuring Undo/Toast stack.
 */

import {
  escHtml,
  formatAuditEvent,
  formatClock,
  formatHarnessBadge,
  formatHealthBadge,
  formatRelativeTime,
  formatUndoSummary,
  formatUpdateMenuDescriptor,
  formatWait,
} from './format.js';
import { SLOW_CONFIRM_MS, formatThemePreferenceLabel } from './store.js';

function evidenceIconSvg(kind) {
  if (kind === 'video') {
    return '<svg viewBox="0 0 14 14" aria-hidden="true"><path d="M4.2 3L11 7L4.2 11V3Z" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linejoin="round"/></svg>';
  }
  if (kind === 'image') {
    return '<svg viewBox="0 0 14 14" aria-hidden="true"><rect x="2" y="2.5" width="10" height="9" rx="1.4" fill="none" stroke="currentColor" stroke-width="1.3"/><circle cx="5.2" cy="5.5" r="0.9" fill="currentColor"/><path d="M2.6 9.8L5.5 7.1L7.8 9.2L9.4 7.8L11.5 9.8" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  }
  if (kind === 'link') {
    return '<svg viewBox="0 0 14 14" aria-hidden="true"><path d="M4.2 9.8L9.8 4.2M5.5 4.2H9.8V8.5" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  }
  return '<svg viewBox="0 0 14 14" aria-hidden="true"><path d="M2.5 3.8H11.5M2.5 7H11.5M2.5 10.2H8.2" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round"/></svg>';
}

function evidenceKindLabel(kind) {
  switch (kind) {
    case 'image': return '图片';
    case 'video': return '录屏';
    case 'link': return '外链';
    default: return '详报';
  }
}

function renderHarnessBadgeHtml(harness, { compact = false } = {}) {
  const badge = formatHarnessBadge(harness);
  if (!badge) return '';
  return `<span class="harness-badge harness-${escHtml(badge.id)}${compact ? ' is-compact' : ''}">${escHtml(badge.label)}</span>`;
}

function renderRoleBadgeHtml(role, { compact = false } = {}) {
  if (role !== 'meta') return '';
  return `<span class="role-badge role-meta${compact ? ' is-compact' : ''}">总管</span>`;
}

function renderEvidenceMicroIconsHtml(evidences) {
  if (!Array.isArray(evidences) || evidences.length === 0) return '';
  const counts = new Map();
  for (const ev of evidences) {
    const k = ev?.kind || 'report';
    counts.set(k, (counts.get(k) || 0) + 1);
  }
  const chips = [];
  for (const [kind, n] of counts.entries()) {
    const label = evidenceKindLabel(kind);
    const title = n > 1 ? `${label} ×${n}` : label;
    chips.push(
      `<span class="rail-ev-chip" title="${escHtml(title)}">${evidenceIconSvg(kind)}${n > 1 ? `<span class="num">${n}</span>` : ''}</span>`,
    );
  }
  return `<div class="rail-item-evidences" aria-hidden="true">${chips.join('')}</div>`;
}

export function autoGrowTextarea(el) {
  el.style.height = 'auto';
  const next = Math.min(92, Math.max(42, el.scrollHeight));
  el.style.height = `${next}px`;
}

export function createRenderer({ $, store, api, isInHost, callbacks }) {
  const { state } = store;
  let infoToastTimer = null;
  let bodyResizeObserver = null;
  let expandSyncRaf = 0;

  function syncExpandButtonVisibility() {
    const bodyWrap = $('decision-body-wrap');
    const bodyEl = $('decision-body');
    const expandBtn = $('btn-expand');
    if (!bodyWrap || !bodyEl || !expandBtn) return;
    if (bodyWrap.classList.contains('hidden')) {
      expandBtn.classList.add('hidden');
      return;
    }
    const { item } = store.getActiveDecision();
    if (!item || !item.body || !item.body.trim()) {
      expandBtn.classList.add('hidden');
      return;
    }
    const draft = store.getDraft(item.key);
    expandBtn.setAttribute('aria-expanded', draft.expanded ? 'true' : 'false');
    if (draft.expanded) {
      expandBtn.textContent = '收起';
      expandBtn.classList.remove('hidden');
      return;
    }
    if (bodyEl.clientHeight === 0) return;
    expandBtn.textContent = '展开';
    const overflows = bodyEl.scrollHeight > bodyEl.clientHeight + 2;
    expandBtn.classList.toggle('hidden', !overflows);
  }

  function scheduleExpandButtonSync() {
    if (expandSyncRaf) cancelAnimationFrame(expandSyncRaf);
    expandSyncRaf = requestAnimationFrame(() => {
      expandSyncRaf = 0;
      syncExpandButtonVisibility();
    });
  }

  function ensureBodyResizeObserver() {
    if (bodyResizeObserver) return;
    const bodyEl = $('decision-body');
    if (!bodyEl) return;
    if (typeof ResizeObserver === 'function') {
      bodyResizeObserver = new ResizeObserver(() => {
        scheduleExpandButtonSync();
      });
      bodyResizeObserver.observe(bodyEl);
    } else if (typeof window !== 'undefined') {
      bodyResizeObserver = { fallback: true };
      window.addEventListener('resize', scheduleExpandButtonSync);
    }
  }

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
    if (updateDot) {
      updateDot.classList.toggle('hidden', !hasUpdate);
    }
    if (scopeBtn) {
      if (hasUpdate) {
        scopeBtn.title = store.isDriftOnlyUpdate()
          ? '本地代码已更新，打开菜单可同步插件'
          : '发现新版本，打开菜单可一键更新';
      } else {
        scopeBtn.title = '切换实例范围或打开菜单';
      }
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
      if (count > 0) {
        triageBadge.textContent = String(count);
        triageBadge.classList.remove('hidden');
      } else {
        triageBadge.classList.add('hidden');
      }
    }

    if (tabOverview) {
      tabOverview.classList.toggle('is-active', isOverview);
      tabOverview.setAttribute('aria-selected', isOverview ? 'true' : 'false');
      const alertCount = state.totalAlerts || 0;
      tabOverview.title = alertCount > 0
        ? `在途总览 (O) · ${alertCount} 项任务需要关注`
        : '在途总览 (O)';
    }
    if (overviewBadge) {
      const badgeCount = state.totalInProgress || 0;
      if (badgeCount > 0) {
        overviewBadge.textContent = String(badgeCount);
        overviewBadge.classList.remove('hidden');
      } else {
        overviewBadge.classList.add('hidden');
      }
    }
    if (alertDot) {
      alertDot.classList.toggle('hidden', !(state.totalAlerts > 0));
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
      if (desc.isAvailable) {
        callbacks.onApplyUpdate();
      } else {
        callbacks.onCheckUpdate();
      }
    });
    return btn;
  }

  function renderScopeMenu() {
    const menu = $('scope-menu');
    menu.textContent = '';

    const updateDesc = formatUpdateMenuDescriptor(state.updateStatus, {
      busy: state.updateBusy,
      phase: state.updatePhase,
    });

    // Top-pin update action when an update or local plugin drift is detected
    if (updateDesc.isAvailable) {
      menu.appendChild(createUpdateMenuButton(updateDesc));
      const divTop = document.createElement('div');
      divTop.className = 'menu-divider';
      menu.appendChild(divTop);
    }

    if (state.currentLead) {
      const currInst = state.instances.find((i) => i.name === state.currentLead);
      const item = document.createElement('button');
      item.type = 'button';
      item.className = `menu-item${state.scope === 'current' ? ' is-active' : ''}`;
      item.setAttribute('role', 'menuitem');
      const roleHtml = renderRoleBadgeHtml(currInst?.role, { compact: true });
      const harnessHtml = renderHarnessBadgeHtml(currInst?.harness, { compact: true });
      const alertHtml = currInst && currInst.alertCount > 0
        ? `<span class="menu-alert-dot" title="${currInst.alertCount} 项异常提醒" aria-hidden="true"></span>`
        : '';
      item.innerHTML = `<span class="menu-item-main"><span class="menu-item-label">当前实例（${escHtml(state.currentLead)}）</span>${roleHtml}${harnessHtml}</span><span class="menu-item-right">${alertHtml}<span class="menu-item-meta num">${currInst ? currInst.pendingCount : 0}</span></span>`;
      item.addEventListener('click', () => callbacks.onSelectScope('current', ''));
      menu.appendChild(item);
    }

    const allItem = document.createElement('button');
    allItem.type = 'button';
    allItem.className = `menu-item${state.scope === 'all' ? ' is-active' : ''}`;
    allItem.setAttribute('role', 'menuitem');
    const allAlertHtml = state.totalAlertsAll > 0
      ? `<span class="menu-alert-dot" title="${state.totalAlertsAll} 项异常提醒" aria-hidden="true"></span>`
      : '';
    allItem.innerHTML = `<span class="menu-item-main"><span class="menu-item-label">全部实例</span></span><span class="menu-item-right">${allAlertHtml}<span class="menu-item-meta num">${state.totalPendingAll}</span></span>`;
    allItem.addEventListener('click', () => callbacks.onSelectScope('all', ''));
    menu.appendChild(allItem);

    const showPerInstance =
      state.instances.length > 1 ||
      (state.instances.length === 1 && !state.currentLead);
    if (showPerInstance) {
      const div = document.createElement('div');
      div.className = 'menu-divider';
      menu.appendChild(div);

      for (const inst of state.instances) {
        const btn = document.createElement('button');
        btn.type = 'button';
        const isActive = state.scope === 'lead' && state.selectedLead === inst.name;
        btn.className = `menu-item${isActive ? ' is-active' : ''}`;
        btn.setAttribute('role', 'menuitem');
        const roleHtml = renderRoleBadgeHtml(inst.role, { compact: true });
        const harnessHtml = renderHarnessBadgeHtml(inst.harness, { compact: true });
        const alertHtml = inst.alertCount > 0
          ? `<span class="menu-alert-dot" title="${inst.alertCount} 项异常提醒" aria-hidden="true"></span>`
          : '';
        btn.innerHTML = `<span class="menu-item-main"><span class="menu-item-label">${escHtml(inst.name)}</span>${roleHtml}${harnessHtml}</span><span class="menu-item-right">${alertHtml}<span class="menu-item-meta num">${inst.pendingCount}</span></span>`;
        btn.addEventListener('click', () => callbacks.onSelectScope('lead', inst.name));
        menu.appendChild(btn);
      }
    }

    const divBottom = document.createElement('div');
    divBottom.className = 'menu-divider';
    menu.appendChild(divBottom);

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

    const copyBtn = document.createElement('button');
    copyBtn.type = 'button';
    copyBtn.className = 'menu-item';
    copyBtn.setAttribute('role', 'menuitem');
    copyBtn.innerHTML = `<span class="menu-item-label">复制本机 Web 地址</span><span class="menu-item-meta" id="copy-url-status"></span>`;
    copyBtn.addEventListener('click', () => callbacks.onCopyPanelUrl(copyBtn));
    menu.appendChild(copyBtn);
  }

  function renderQueueRail() {
    const rail = $('queue-rail');
    const railList = $('queue-rail-list');
    const railCount = $('queue-rail-count');
    const workspace = $('workspace');
    if (!rail || !railList) return;

    const { list, item: currentItem } = store.getActiveDecision();
    const shouldShow = state.viewMode === 'triage' && (list.length > 0 || state.snoozedItems.length > 0);
    rail.classList.toggle('hidden', !shouldShow);
    workspace?.classList.toggle('has-queue-rail', shouldShow);
    workspace?.classList.toggle('is-overview-mode', state.viewMode === 'overview');

    if (!shouldShow) return;

    if (railCount) railCount.textContent = String(list.length);
    const prevScroll = railList.scrollTop;
    railList.textContent = '';
    const nowMs = Date.now();

    let currentBtn = null;
    for (const dec of list) {
      const wait = formatWait(dec.sinceMs, nowMs);
      const isCurrent = Boolean(currentItem && dec.key === currentItem.key);
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = `rail-item${isCurrent ? ' is-current' : ''}`;
      btn.setAttribute('role', 'option');
      btn.setAttribute('aria-selected', isCurrent ? 'true' : 'false');
      btn.dataset.decisionKey = dec.key;

      const harnessHtml = renderHarnessBadgeHtml(dec.harness, { compact: true });
      const issueHtml = dec.issue?.id ? `<span class="rail-item-issue num">${escHtml(dec.issue.id)}</span>` : '';
      const dotHtml = wait.isUrgent ? '<span class="urgent-dot" aria-hidden="true"></span>' : '';
      const evHtml = renderEvidenceMicroIconsHtml(dec.evidences);

      btn.innerHTML = `
        <div class="rail-item-meta">
          <span class="rail-item-source">
            <span class="rail-item-lead">${escHtml(dec.leadName)}</span>
            ${harnessHtml}
            ${issueHtml}
          </span>
          <span class="rail-item-wait num${wait.isOverdue ? ' is-overdue' : ''}">${dotHtml}<span>${escHtml(wait.label)}</span></span>
        </div>
        <div class="rail-item-title">${escHtml(dec.title)}</div>
        ${evHtml}
      `;
      btn.addEventListener('click', () => callbacks.onJumpToDecision(dec.key));
      railList.appendChild(btn);
      if (isCurrent) currentBtn = btn;
    }

    if (state.snoozedItems.length > 0) {
      const sHead = document.createElement('div');
      sHead.className = 'rail-section-label';
      sHead.innerHTML = `<span>稍后处理</span><span class="num">${state.snoozedItems.length}</span>`;
      railList.appendChild(sHead);

      for (const sItem of state.snoozedItems) {
        const sBtn = document.createElement('button');
        sBtn.type = 'button';
        sBtn.className = 'rail-snoozed-item';
        sBtn.title = `点击立即恢复：${sItem.title}`;
        sBtn.innerHTML = `<span class="rail-snoozed-title">${escHtml(sItem.title)}</span><span class="rail-snoozed-time num">${escHtml(formatClock(sItem.untilMs, nowMs))}</span>`;
        sBtn.addEventListener('click', () => callbacks.onUnsnoozeOne(sItem.key));
        railList.appendChild(sBtn);
      }
    }

    railList.scrollTop = prevScroll;
    if (currentBtn && typeof currentBtn.scrollIntoView === 'function') {
      currentBtn.scrollIntoView({ block: 'nearest' });
    }
  }

  function renderQueueStrip() {
    const strip = $('queue-strip');
    if (!strip) return;
    const { list, index } = store.getActiveDecision();
    const count = list.length;

    if (state.viewMode === 'triage' && count > 0) {
      strip.classList.remove('hidden');
      $('queue-pos').textContent = `${index + 1} / ${count}`;
      $('btn-prev').disabled = index <= 0;
      $('btn-next').disabled = index >= count - 1;
      const fill = $('queue-progress-fill');
      if (fill) {
        const pct = Math.max(4, Math.min(100, Math.round(((index + 1) / count) * 100)));
        fill.style.width = `${pct}%`;
      }
    } else {
      strip.classList.add('hidden');
      $('queue-popover')?.classList.add('hidden');
    }
  }

  function renderQueuePopover() {
    const pop = $('queue-popover');
    pop.textContent = '';

    const { list, item: currentItem } = store.getActiveDecision();
    const nowMs = Date.now();

    const header = document.createElement('div');
    header.className = 'menu-section-title';
    header.setAttribute('role', 'presentation');
    header.innerHTML = `<span>待你决定</span><span class="num">${list.length}</span>`;
    pop.appendChild(header);

    for (const dec of list) {
      const wait = formatWait(dec.sinceMs, nowMs);
      const isCurrent = Boolean(currentItem && dec.key === currentItem.key);
      const row = document.createElement('button');
      row.type = 'button';
      row.className = `queue-row${isCurrent ? ' is-current' : ''}`;
      row.setAttribute('role', 'option');
      row.setAttribute('aria-selected', isCurrent ? 'true' : 'false');
      const dot = wait.isUrgent ? '<span class="urgent-dot" aria-hidden="true"></span>' : '';
      const harnessHtml = renderHarnessBadgeHtml(dec.harness, { compact: true });
      const issuePart = dec.issue?.id ? ` · ${escHtml(dec.issue.id)}` : '';
      const evHtml = renderEvidenceMicroIconsHtml(dec.evidences);
      row.innerHTML = `
        <div class="queue-row-top">
          <span class="queue-row-title">${dot}<span class="queue-row-title-text">${escHtml(dec.title)}</span></span>
          <span class="queue-row-wait num${wait.isOverdue ? ' is-overdue' : ''}">${escHtml(wait.label)}</span>
        </div>
        <div class="queue-row-bottom">
          <span class="queue-row-sub"><span class="queue-row-lead">${escHtml(dec.leadName)}</span>${harnessHtml}${issuePart}</span>
          ${evHtml}
        </div>
      `;
      row.addEventListener('click', () => callbacks.onJumpToDecision(dec.key));
      pop.appendChild(row);
    }

    if (state.snoozedItems.length > 0) {
      const div = document.createElement('div');
      div.className = 'menu-divider';
      div.setAttribute('role', 'presentation');
      pop.appendChild(div);

      const sHeader = document.createElement('div');
      sHeader.className = 'menu-section-title';
      sHeader.setAttribute('role', 'presentation');
      sHeader.innerHTML = `<span>稍后处理</span><span class="num">${state.snoozedItems.length}</span>`;
      pop.appendChild(sHeader);

      for (const sItem of state.snoozedItems) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'menu-item';
        btn.setAttribute('role', 'option');
        btn.setAttribute('aria-selected', 'false');
        btn.innerHTML = `<span class="menu-item-label">${escHtml(sItem.title)}</span><span class="menu-item-meta num">${escHtml(formatClock(sItem.untilMs, nowMs))}</span>`;
        btn.addEventListener('click', () => callbacks.onUnsnoozeOne(sItem.key));
        pop.appendChild(btn);
      }
    }

    const inFlightList = store.getCombinedInFlight();
    if (inFlightList.length > 0) {
      const div = document.createElement('div');
      div.className = 'menu-divider';
      div.setAttribute('role', 'presentation');
      pop.appendChild(div);

      const fHeader = document.createElement('div');
      fHeader.className = 'menu-section-title';
      fHeader.setAttribute('role', 'presentation');
      fHeader.innerHTML = `<span>等待大管家确认</span><span class="num">${inFlightList.length}</span>`;
      pop.appendChild(fHeader);
    }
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

  function renderEmptyState() {
    $('triage-view').classList.add('hidden');
    $('overview-view')?.classList.add('hidden');
    callbacks.onClosePreviewSilent();

    const empty = $('empty-state');
    empty.classList.remove('hidden');

    const titleEl = $('empty-title');
    const subEl = $('empty-sub');
    const actionsEl = $('empty-actions');
    subEl.textContent = '';
    subEl.classList.add('hidden');
    actionsEl.textContent = '';
    actionsEl.classList.add('hidden');

    const inFlightCount = store.getCombinedInFlight().length;
    const isFilteredSingleLead = state.scope === 'current' || state.scope === 'lead';
    const otherPending = isFilteredSingleLead ? state.otherInstancesPendingCount : 0;

    if (inFlightCount > 0) {
      titleEl.textContent = '已全部回复';
      subEl.textContent = `正在等待大管家处理 ${inFlightCount} 项`;
      subEl.classList.remove('hidden');
    } else if (isFilteredSingleLead && otherPending > 0) {
      titleEl.textContent =
        state.scope === 'lead'
          ? state.selectedLead
            ? `${state.selectedLead} 已清零`
            : '当前筛选实例已清零'
          : '当前实例已清零';
    } else {
      titleEl.textContent = '全部清零';
    }

    if (otherPending > 0) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'empty-link';
      btn.textContent = `查看其他 ${otherPending} 项 →`;
      btn.addEventListener('click', () => callbacks.onSelectScope('all', ''));
      actionsEl.appendChild(btn);
      actionsEl.classList.remove('hidden');
    }

    if (state.snoozedCount > 0) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'empty-link';
      btn.textContent = `${state.snoozedCount} 项稍后处理 · 恢复查看 →`;
      btn.addEventListener('click', () => callbacks.onUnsnoozeAll());
      actionsEl.appendChild(btn);
      actionsEl.classList.remove('hidden');
    }

    const inProgCount = state.totalInProgress > 0 ? state.totalInProgress : state.totalInProgressAll;
    if (inProgCount > 0) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'empty-link';
      btn.textContent = `查看在途任务 (${inProgCount}) →`;
      btn.addEventListener('click', () => {
        callbacks.onOpenOverview({
          switchToAll: state.totalInProgress === 0 && state.totalInProgressAll > 0,
        });
      });
      actionsEl.appendChild(btn);
      actionsEl.classList.remove('hidden');
    }
  }

  function renderWaitTime(item) {
    const waitEl = $('meta-wait');
    const wait = formatWait(item.sinceMs, Date.now(), { verbose: true });
    waitEl.className = `meta-wait num${wait.isOverdue ? ' is-overdue' : ''}`;
    waitEl.innerHTML = `${wait.isUrgent ? '<span class="urgent-dot" aria-hidden="true"></span>' : ''}<span>${escHtml(wait.label)}</span>`;
  }

  function updateSendButton(item) {
    const draft = item ? store.getDraft(item.key) : null;
    const canSend = Boolean(draft && (draft.selectedOption || draft.note.trim()));
    $('btn-send').disabled = !canSend;
  }

  function renderComposer(item) {
    const draft = store.getDraft(item.key);
    const optRow = $('option-row');
    optRow.textContent = '';

    if (item.options && item.options.length > 0) {
      optRow.classList.remove('hidden');
      item.options.forEach((opt, idx) => {
        const selected = draft.selectedOption === opt.label;
        const row = document.createElement('div');
        row.className = `option-item${selected ? ' is-selected' : ''}${opt.recommended ? ' is-recommended' : ''}`;

        const selectBtn = document.createElement('button');
        selectBtn.type = 'button';
        selectBtn.className = 'option-select-btn';
        selectBtn.setAttribute('aria-pressed', selected ? 'true' : 'false');
        selectBtn.title = idx < 3 ? `点击选中并可补充条件（快捷键 ${idx + 1}）` : '点击选中并可补充条件';

        const indicatorHtml = selected
          ? '<span class="option-indicator is-checked" aria-hidden="true"><svg class="option-check" viewBox="0 0 12 12"><path d="M2.2 6.4L4.8 9L9.8 3.4" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg></span>'
          : idx < 3
            ? `<span class="option-indicator option-kbd num" aria-hidden="true">${idx + 1}</span>`
            : '<span class="option-indicator option-dot" aria-hidden="true"></span>';

        const recHtml = opt.recommended ? '<span class="option-rec">推荐</span>' : '';
        selectBtn.innerHTML = `${indicatorHtml}<span class="option-label">${escHtml(opt.label)}</span>${recHtml}`;
        selectBtn.addEventListener('click', () => callbacks.onToggleOption(item, opt.label, { focusInput: true }));
        row.appendChild(selectBtn);

        if (opt.recommended && typeof callbacks.onQuickSendOption === 'function') {
          const quickBtn = document.createElement('button');
          quickBtn.type = 'button';
          quickBtn.className = 'option-quick-send';
          quickBtn.textContent = '直接发';
          quickBtn.title = `一键发送「${opt.label}」（5 秒内可撤销）`;
          quickBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            callbacks.onQuickSendOption(item, opt.label);
          });
          row.appendChild(quickBtn);
        }

        optRow.appendChild(row);
      });
    } else {
      optRow.classList.add('hidden');
    }

    const input = $('composer-input');
    if (input.value !== draft.note) {
      input.value = draft.note;
    }
    input.placeholder = draft.selectedOption ? '补充条件（可选）…' : '写下你的决定…';
    autoGrowTextarea(input);
    updateSendButton(item);
  }

  function renderEvidenceCards(item) {
    const evRow = $('evidence-row');
    evRow.textContent = '';

    if (!item.evidences || item.evidences.length === 0) {
      evRow.classList.add('hidden');
      return;
    }

    evRow.classList.remove('hidden');
    const reportIdx = item.evidences.findIndex((ev) => ev.kind === 'report');
    const shortcutEIdx = reportIdx !== -1 ? reportIdx : 0;
    const videoIdx = item.evidences.findIndex((ev) => ev.kind === 'video');
    const shortcutRIdx = videoIdx !== -1 ? videoIdx : item.evidences.findIndex((ev) => ev.kind === 'image');

    item.evidences.forEach((ev, idx) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      const isActive = Boolean(
        state.preview &&
          state.preview.source !== 'overview' &&
          state.preview.decisionKey === item.key &&
          state.preview.evidenceIndex === idx,
      );
      btn.className = `evidence-card ev-kind-${ev.kind || 'report'}${isActive ? ' is-active' : ''}`;
      btn.setAttribute('aria-pressed', isActive ? 'true' : 'false');

      const keys = [];
      if (idx === shortcutEIdx) keys.push('E');
      if (idx === shortcutRIdx && idx !== shortcutEIdx) keys.push('R');
      btn.title = keys.length > 0 ? `${ev.label} (${keys.join('/')})` : ev.label;

      if (ev.kind === 'image') {
        const thumbWrap = document.createElement('span');
        thumbWrap.className = 'ev-thumb-wrap';

        const fallback = document.createElement('span');
        fallback.className = 'ev-thumb-fallback hidden';
        fallback.innerHTML = evidenceIconSvg('image');

        const rawPath = ev.rawTarget || ev.path || '';
        if (rawPath && api && typeof api.buildFileUrl === 'function') {
          const img = document.createElement('img');
          img.className = 'ev-thumb';
          img.alt = '';
          img.loading = 'lazy';
          img.src = api.buildFileUrl(item.leadName, rawPath);
          img.addEventListener('error', () => {
            img.classList.add('hidden');
            fallback.classList.remove('hidden');
          });
          thumbWrap.appendChild(img);
        } else {
          fallback.classList.remove('hidden');
        }
        thumbWrap.appendChild(fallback);
        btn.appendChild(thumbWrap);
      } else {
        const iconBox = document.createElement('span');
        iconBox.className = 'ev-icon-box';
        iconBox.innerHTML = evidenceIconSvg(ev.kind);
        btn.appendChild(iconBox);
      }

      const textWrap = document.createElement('span');
      textWrap.className = 'ev-card-text';
      const labelEl = document.createElement('span');
      labelEl.className = 'ev-card-label';
      labelEl.textContent = ev.label;
      const subEl = document.createElement('span');
      subEl.className = 'ev-card-sub';
      subEl.textContent = evidenceKindLabel(ev.kind);
      textWrap.appendChild(labelEl);
      textWrap.appendChild(subEl);
      btn.appendChild(textWrap);

      btn.addEventListener('click', () => callbacks.onOpenEvidence(item, idx));
      evRow.appendChild(btn);
    });
  }

  function renderDecisionLetter(item) {
    $('empty-state').classList.add('hidden');
    $('overview-view')?.classList.add('hidden');
    $('triage-view').classList.remove('hidden');

    $('meta-lead').textContent = item.leadName;

    const harnessSlot = $('meta-harness-slot');
    if (harnessSlot) {
      const hHtml = renderHarnessBadgeHtml(item.harness, { compact: true });
      harnessSlot.innerHTML = hHtml;
      harnessSlot.classList.toggle('hidden', !hHtml);
    }

    const issueSlot = $('meta-issue-slot');
    issueSlot.textContent = '';
    if (item.issue && item.issue.id) {
      $('meta-sep').classList.remove('hidden');
      if (item.issue.url) {
        const a = document.createElement('a');
        a.className = 'meta-issue-link';
        a.href = item.issue.url;
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
        a.textContent = item.issue.id;
        a.addEventListener('click', (e) => {
          if (isInHost && window.sidecar?.ui?.openExternal) {
            e.preventDefault();
            callbacks.onOpenExternalUrl(item.issue.url);
          }
        });
        issueSlot.appendChild(a);
      } else {
        const sp = document.createElement('span');
        sp.textContent = item.issue.id;
        issueSlot.appendChild(sp);
      }
    } else {
      $('meta-sep').classList.add('hidden');
    }

    renderWaitTime(item);
    $('decision-title').textContent = item.title;

    const draft = store.getDraft(item.key);
    const bodyWrap = $('decision-body-wrap');
    const bodyEl = $('decision-body');
    const expandBtn = $('btn-expand');

    if (item.body && item.body.trim()) {
      bodyWrap.classList.remove('hidden');
      bodyEl.textContent = item.body;
      bodyEl.classList.toggle('is-clamped', !draft.expanded);
      expandBtn.textContent = draft.expanded ? '收起' : '展开';
      expandBtn.setAttribute('aria-expanded', draft.expanded ? 'true' : 'false');
      expandBtn.classList.add('hidden');

      ensureBodyResizeObserver();
      scheduleExpandButtonSync();
    } else {
      bodyWrap.classList.add('hidden');
      expandBtn.classList.add('hidden');
    }

    renderEvidenceCards(item);
    renderComposer(item);
  }

  function renderOverview() {
    $('triage-view').classList.add('hidden');
    $('empty-state').classList.add('hidden');
    $('queue-strip')?.classList.add('hidden');
    $('queue-popover')?.classList.add('hidden');

    const overviewView = $('overview-view');
    overviewView.classList.remove('hidden');

    const metaEl = $('overview-meta');
    const healthSummaryEl = $('overview-health-summary');
    const scrollEl = $('overview-scroll');
    const prevScrollTop = scrollEl.scrollTop;
    const data = state.overviewData;
    const nowMs = Date.now();

    if (!data) {
      metaEl.textContent = '';
      if (healthSummaryEl) {
        healthSummaryEl.textContent = '';
        healthSummaryEl.classList.add('hidden');
      }
      scrollEl.innerHTML = '<div class="overview-container"><div class="ov-empty">正在加载在途状态…</div></div>';
      return;
    }

    const metaParts = [];
    metaParts.push(`${data.totalInProgress || 0} 进行中`);
    metaParts.push(`${data.totalMonitors || 0} 监听`);
    metaEl.textContent = metaParts.join(' · ');

    const instances = data.instances || [];
    let readyTotal = 0;
    let stalledTotal = 0;
    let nextReadyTotal = 0;
    for (const inst of instances) {
      readyTotal += inst.health?.readyToCollectCount || 0;
      stalledTotal += inst.health?.stalledCount || 0;
      nextReadyTotal += inst.health?.nextReadyCount || 0;
    }

    if (healthSummaryEl) {
      healthSummaryEl.textContent = '';
      const pills = [];
      if (readyTotal > 0) pills.push({ cls: 'is-ready', text: `${readyTotal} 待收菜` });
      if (stalledTotal > 0) pills.push({ cls: 'is-amber', text: `${stalledTotal} 疑似停滞` });
      if (nextReadyTotal > 0) pills.push({ cls: 'is-accent', text: `${nextReadyTotal} 可启动` });
      if (pills.length > 0) {
        for (const p of pills) {
          const sp = document.createElement('span');
          sp.className = `ov-health-pill num ${p.cls}`;
          sp.textContent = p.text;
          healthSummaryEl.appendChild(sp);
        }
        healthSummaryEl.classList.remove('hidden');
      } else {
        healthSummaryEl.classList.add('hidden');
      }
    }

    scrollEl.textContent = '';
    const container = document.createElement('div');
    container.className = 'overview-container';

    if (instances.length === 0) {
      container.innerHTML = '<div class="ov-empty">当前范围下暂无活跃大管家实例</div>';
      scrollEl.appendChild(container);
      return;
    }

    for (const inst of instances) {
      const sec = document.createElement('section');
      sec.className = `ov-instance${inst.health?.needsAttention ? ' has-attention' : ''}`;

      // Header row: name + harness badge + current badge + relative updated time | pending link + conversation link
      const head = document.createElement('div');
      head.className = 'ov-instance-head';

      const ident = document.createElement('div');
      ident.className = 'ov-instance-ident';

      const nameEl = document.createElement('span');
      nameEl.className = 'ov-instance-name';
      nameEl.textContent = inst.name;
      ident.appendChild(nameEl);

      if (inst.role === 'meta') {
        const roleEl = document.createElement('span');
        roleEl.className = 'role-badge role-meta';
        roleEl.textContent = '总管';
        ident.appendChild(roleEl);
      }

      const instHarnessBadge = formatHarnessBadge(inst.harness);
      if (instHarnessBadge) {
        const hEl = document.createElement('span');
        hEl.className = `harness-badge harness-${instHarnessBadge.id}`;
        hEl.textContent = instHarnessBadge.label;
        ident.appendChild(hEl);
      }

      if (inst.isCurrent) {
        const curBadge = document.createElement('span');
        curBadge.className = 'ov-badge-current';
        curBadge.textContent = '当前';
        ident.appendChild(curBadge);
      }

      const relText = formatRelativeTime(inst.stateMtimeMs, nowMs) || inst.updatedAt || '';
      if (relText) {
        const updEl = document.createElement('span');
        updEl.className = 'ov-updated num';
        if (typeof inst.stateMtimeMs === 'number' && Number.isFinite(inst.stateMtimeMs)) {
          updEl.dataset.mtimeMs = String(inst.stateMtimeMs);
        }
        if (inst.updatedAt) {
          updEl.title = `更新时间：${inst.updatedAt}`;
        }
        updEl.textContent = relText;
        ident.appendChild(updEl);
      }

      head.appendChild(ident);

      const actions = document.createElement('div');
      actions.className = 'ov-instance-actions';

      if (inst.pendingCount > 0) {
        const pendingBtn = document.createElement('button');
        pendingBtn.type = 'button';
        pendingBtn.className = 'ov-pending-link num';
        pendingBtn.textContent = `${inst.pendingCount} 项待拍板`;
        pendingBtn.addEventListener('click', () => callbacks.onJumpToInstanceTriage(inst));
        actions.appendChild(pendingBtn);
      }

      if (inst.owner) {
        const convBtn = document.createElement('button');
        convBtn.type = 'button';
        convBtn.className = 'ov-action-link';
        convBtn.textContent = '看会话 ↗';
        convBtn.addEventListener('click', () => {
          callbacks.onFocusConversation({
            leadName: inst.name,
            owner: inst.owner,
            title: '',
          });
        });
        actions.appendChild(convBtn);
      }

      if (actions.childElementCount > 0) {
        head.appendChild(actions);
      }
      sec.appendChild(head);

      if (inst.scope) {
        const scopeEl = document.createElement('div');
        scopeEl.className = 'ov-scope';
        scopeEl.textContent = inst.scope;
        scopeEl.title = inst.scope;
        sec.appendChild(scopeEl);
      }

      // Environment: workspace & monitors
      const hasWorkspace = Boolean(inst.workspace);
      const monitors = inst.monitors || [];
      if (hasWorkspace || monitors.length > 0) {
        const envEl = document.createElement('div');
        envEl.className = 'ov-env';

        if (hasWorkspace) {
          const wsRow = document.createElement('div');
          wsRow.className = 'ov-workspace';
          wsRow.title = inst.workspace;
          wsRow.innerHTML = `<span class="ov-env-label">目录</span><span class="ov-workspace-path">${escHtml(inst.workspace)}</span>`;
          envEl.appendChild(wsRow);
        }

        if (monitors.length > 0) {
          const monWrap = document.createElement('div');
          monWrap.className = 'ov-monitors';
          for (const mon of monitors) {
            const monRow = document.createElement('div');
            monRow.className = 'ov-monitor-item';
            monRow.innerHTML = `<span class="ov-monitor-dot" aria-hidden="true"></span><span>${escHtml(mon)}</span>`;
            monWrap.appendChild(monRow);
          }
          envEl.appendChild(monWrap);
        }

        sec.appendChild(envEl);
      }

      // In-progress tasks with Watchdog health badges
      const inProgress = inst.inProgress || [];
      if (inProgress.length > 0) {
        const taskSec = document.createElement('div');
        taskSec.className = 'ov-section';

        const label = document.createElement('div');
        label.className = 'ov-section-label';
        label.innerHTML = `进行中 <span class="num">${inProgress.length}</span>`;
        taskSec.appendChild(label);

        const ul = document.createElement('ul');
        ul.className = 'ov-task-list';
        for (const task of inProgress) {
          const badge = formatHealthBadge(task);
          const li = document.createElement('li');
          li.className = `ov-task-item${
            badge.status === 'ready_to_collect'
              ? ' is-attention-ready'
              : badge.status === 'stalled'
                ? ' is-attention-stalled'
                : ''
          }`;

          const main = document.createElement('div');
          main.className = 'ov-task-main';
          if (task.taskId) {
            const idEl = document.createElement('span');
            idEl.className = 'ov-task-id num';
            idEl.textContent = task.taskId;
            main.appendChild(idEl);
          }
          const titleEl = document.createElement('span');
          titleEl.className = 'ov-task-title';
          titleEl.textContent = task.title;
          main.appendChild(titleEl);

          if (badge.label) {
            const badgeEl = document.createElement('span');
            badgeEl.className = `ov-health-badge is-${badge.tone} num`;
            badgeEl.textContent = badge.label;
            main.appendChild(badgeEl);
          }

          if (badge.status === 'ready_to_collect' && badge.summaryFile) {
            const sumPreviewKey = `overview::${inst.name}::${badge.summaryFile}`;
            const isSumActive = Boolean(
              state.preview &&
                state.preview.source === 'overview' &&
                state.preview.decisionKey === sumPreviewKey,
            );
            const jumpBtn = document.createElement('button');
            jumpBtn.type = 'button';
            jumpBtn.className = `ov-summary-jump-btn${isSumActive ? ' is-active' : ''}`;
            jumpBtn.textContent = '看简报';
            jumpBtn.title = `打开就绪简报 ${badge.summaryFile}`;
            jumpBtn.addEventListener('click', () => {
              callbacks.onOpenOverviewReport({
                leadName: inst.name,
                reportPath: badge.summaryFile,
                title: `${inst.name} · ${task.taskId || task.title}`,
                label: badge.summaryFile.split('/').pop() || '简报',
              });
            });
            main.appendChild(jumpBtn);
          }

          if (task.modelTier === 'flash') {
            const tag = document.createElement('span');
            tag.className = 'ov-tag-flash';
            tag.textContent = 'flash';
            main.appendChild(tag);
          }
          li.appendChild(main);

          if (task.sublines && task.sublines.length > 0) {
            const subEl = document.createElement('div');
            subEl.className = 'ov-task-sub';
            subEl.textContent = task.sublines.join(' · ');
            li.appendChild(subEl);
          }

          ul.appendChild(li);
        }
        taskSec.appendChild(ul);
        sec.appendChild(taskSec);
      }

      // Recent summaries (max 4 from API)
      const summaries = inst.recentSummaries || [];
      if (summaries.length > 0) {
        const sumSec = document.createElement('div');
        sumSec.className = 'ov-section';

        const label = document.createElement('div');
        label.className = 'ov-section-label';
        label.textContent = '最新简报';
        sumSec.appendChild(label);

        const listEl = document.createElement('div');
        listEl.className = 'ov-summary-list';

        for (const sum of summaries) {
          const sumKey = `${inst.name}::${sum.file}`;
          const isExpanded = state.expandedSummaries.has(sumKey);
          const shortName = sum.file.endsWith('.summary.md')
            ? sum.file.slice(0, -'.summary.md'.length)
            : sum.file;
          const firstLine =
            String(sum.preview || '')
              .split(/\r?\n/)
              .find((l) => l.trim()) || '';
          const teaser = firstLine.replace(/^#+\s*/, '').replace(/^[-*]\s+/, '').trim();
          const sumRelTime = formatRelativeTime(sum.mtimeMs, nowMs);

          const itemEl = document.createElement('div');
          itemEl.className = 'ov-summary-item';

          const rowEl = document.createElement('div');
          rowEl.className = 'ov-summary-row';

          const toggleBtn = document.createElement('button');
          toggleBtn.type = 'button';
          toggleBtn.className = 'ov-summary-toggle';
          toggleBtn.setAttribute('aria-expanded', isExpanded ? 'true' : 'false');
          toggleBtn.title = sum.file;

          const chevSvg =
            '<svg class="ov-summary-chev" viewBox="0 0 12 12" aria-hidden="true">' +
            '<path d="M4.5 3L7.5 6L4.5 9" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"/>' +
            '</svg>';
          const teaserHtml =
            !isExpanded && teaser ? `<span class="ov-summary-teaser">${escHtml(teaser)}</span>` : '';
          const timeHtml = sumRelTime
            ? `<span class="ov-summary-time num" data-mtime-ms="${escHtml(sum.mtimeMs)}">${escHtml(sumRelTime)}</span>`
            : '';
          toggleBtn.innerHTML = `${chevSvg}<span class="ov-summary-name num">${escHtml(shortName)}</span>${teaserHtml}${timeHtml}`;
          toggleBtn.addEventListener('click', () => callbacks.onToggleSummary(sumKey));
          rowEl.appendChild(toggleBtn);

          if (sum.reportFile) {
            const reportKey = `overview::${inst.name}::${sum.reportFile}`;
            const isActive = Boolean(
              state.preview &&
                state.preview.source === 'overview' &&
                state.preview.decisionKey === reportKey,
            );
            const repBtn = document.createElement('button');
            repBtn.type = 'button';
            repBtn.className = `ov-report-btn${isActive ? ' is-active' : ''}`;
            repBtn.textContent = '看详报';
            repBtn.addEventListener('click', () => {
              callbacks.onOpenOverviewReport({
                leadName: inst.name,
                reportPath: sum.reportFile,
                title: `${inst.name} · ${shortName}`,
                label: sum.reportFile.split('/').pop() || '详报',
              });
            });
            rowEl.appendChild(repBtn);
          }

          itemEl.appendChild(rowEl);

          if (isExpanded) {
            const preEl = document.createElement('div');
            preEl.className = 'ov-summary-preview';
            preEl.textContent = sum.preview || '（空简报）';
            itemEl.appendChild(preEl);
          }

          listEl.appendChild(itemEl);
        }

        sumSec.appendChild(listEl);
        sec.appendChild(sumSec);
      }

      // Collapsible Recent Audit Log (max 5 events)
      const recentEvents = Array.isArray(inst.recentEvents) ? inst.recentEvents.slice(0, 5) : [];
      if (recentEvents.length > 0) {
        const evSec = document.createElement('div');
        evSec.className = 'ov-section ov-events-section';

        const isEventsOpen = state.expandedEvents.has(inst.name);
        const toggleBtn = document.createElement('button');
        toggleBtn.type = 'button';
        toggleBtn.className = 'ov-events-toggle';
        toggleBtn.setAttribute('aria-expanded', isEventsOpen ? 'true' : 'false');
        const chevSvg =
          '<svg class="ov-summary-chev" viewBox="0 0 12 12" aria-hidden="true">' +
          '<path d="M4.5 3L7.5 6L4.5 9" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"/>' +
          '</svg>';
        toggleBtn.innerHTML = `${chevSvg}<span>最近流转记录</span><span class="ov-events-count num">${recentEvents.length}</span>`;
        toggleBtn.addEventListener('click', () => callbacks.onToggleEvents(inst.name));
        evSec.appendChild(toggleBtn);

        if (isEventsOpen) {
          const ul = document.createElement('ul');
          ul.className = 'ov-events-list';
          for (const rawEv of recentEvents) {
            const ev = formatAuditEvent(rawEv, nowMs);
            const li = document.createElement('li');
            li.className = 'ov-event-item';
            const deliveryHtml = ev.deliveryLabel
              ? `<span class="ov-event-delivery">${escHtml(ev.deliveryLabel)}</span>`
              : '';
            const timeHtml = ev.timeLabel
              ? `<span class="ov-event-time num"${ev.ts !== null ? ` data-mtime-ms="${escHtml(ev.ts)}"` : ''}>${escHtml(ev.timeLabel)}</span>`
              : '';
            li.innerHTML = `
              <span class="ov-event-action is-${escHtml(ev.tone)}">${escHtml(ev.action)}</span>
              <span class="ov-event-detail">${escHtml(ev.detail || '—')}</span>
              ${deliveryHtml}
              ${timeHtml}
            `;
            ul.appendChild(li);
          }
          evSec.appendChild(ul);
        }

        sec.appendChild(evSec);
      }

      if (
        !hasWorkspace &&
        monitors.length === 0 &&
        inProgress.length === 0 &&
        summaries.length === 0 &&
        recentEvents.length === 0
      ) {
        const quietEl = document.createElement('div');
        quietEl.className = 'ov-quiet';
        quietEl.textContent = '当前无在途任务';
        sec.appendChild(quietEl);
      }

      container.appendChild(sec);
    }

    scrollEl.appendChild(container);
    scrollEl.scrollTop = prevScrollTop;
  }

  function refreshOverviewTimestamps() {
    const scrollEl = $('overview-scroll');
    if (!scrollEl) return;
    const nowMs = Date.now();
    for (const el of scrollEl.querySelectorAll('[data-mtime-ms]')) {
      const ms = Number(el.dataset.mtimeMs);
      if (Number.isFinite(ms)) {
        el.textContent = formatRelativeTime(ms, nowMs);
      }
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
    if (undoTextEl.textContent !== text) {
      undoTextEl.textContent = text;
    }
    const countdownEl = $('undo-countdown');
    const countdownText = `${secs}s`;
    if (countdownEl.textContent !== countdownText) {
      countdownEl.textContent = countdownText;
    }
    bar.classList.remove('hidden');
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

  function hideInfoToast() {
    if (infoToastTimer) {
      clearTimeout(infoToastTimer);
      infoToastTimer = null;
    }
    $('info-bar')?.classList.add('hidden');
    syncToastStackVisibility();
  }

  function showErrorToast(message, retryEntry) {
    state.lastError = { message, retryEntry };
    $('error-text').textContent = message;
    $('btn-retry').classList.toggle('hidden', !retryEntry);
    $('error-bar').classList.remove('hidden');
    syncToastStackVisibility();
  }

  function hideErrorToast() {
    state.lastError = null;
    $('error-bar').classList.add('hidden');
    syncToastStackVisibility();
  }

  function renderAll() {
    renderTopbar();
    renderUndoBar();
    renderQueueRail();
    renderQueueStrip();

    if (state.viewMode === 'overview') {
      renderOverview();
      return;
    }

    $('overview-view')?.classList.add('hidden');
    if (state.preview && state.preview.source === 'overview') {
      callbacks.onClosePreviewSilent();
    }

    const { item } = store.getActiveDecision();
    if (!item) {
      renderEmptyState();
      return;
    }
    if (state.preview && state.preview.decisionKey !== item.key) {
      if (typeof callbacks.onSyncPreviewForDecision === 'function') {
        callbacks.onSyncPreviewForDecision(item);
      } else {
        callbacks.onClosePreviewSilent();
      }
    }
    renderDecisionLetter(item);
  }

  return {
    renderTopbar,
    renderScopeMenu,
    renderQueueRail,
    renderQueueStrip,
    renderQueuePopover,
    renderInflightPopover,
    renderEmptyState,
    renderDecisionLetter,
    renderOverview,
    refreshOverviewTimestamps,
    renderWaitTime,
    renderComposer,
    updateSendButton,
    renderUndoBar,
    showInfoToast,
    hideInfoToast,
    showErrorToast,
    hideErrorToast,
    renderAll,
  };
}
