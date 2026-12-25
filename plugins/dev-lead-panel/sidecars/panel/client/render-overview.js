/**
 * Frontend View Renderer — In-Progress Task Health Radar Overview,
 * Watchdog Badges, Recent Summaries & Collapsible Audit Log Timeline.
 */

import {
  escHtml,
  formatAuditEvent,
  formatHarnessBadge,
  formatHealthBadge,
  formatRelativeTime,
} from './format.js';
import { bindPluginSlotInteractions, renderOverviewPluginCardsHtml } from './render-plugin-slots.js';

const CHEV_SVG =
  '<svg class="ov-summary-chev" viewBox="0 0 12 12" aria-hidden="true">' +
  '<path d="M4.5 3L7.5 6L4.5 9" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"/>' +
  '</svg>';

export function createOverviewRenderer({ $, store, isInHost = false, callbacks }) {
  const { state } = store;

  function renderInstanceHeader(inst, nowMs) {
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

    const harnessBadge = formatHarnessBadge(inst.harness);
    if (harnessBadge) {
      const hEl = document.createElement('span');
      hEl.className = `harness-badge harness-${harnessBadge.id}`;
      hEl.textContent = harnessBadge.label;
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
      if (inst.updatedAt) updEl.title = `更新时间：${inst.updatedAt}`;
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
        callbacks.onFocusConversation({ leadName: inst.name, owner: inst.owner, title: '' });
      });
      actions.appendChild(convBtn);
    }
    if (actions.childElementCount > 0) head.appendChild(actions);
    return head;
  }

  function renderEnvSection(inst) {
    const monitors = inst.monitors || [];
    if (!inst.workspace && monitors.length === 0) return null;
    const envEl = document.createElement('div');
    envEl.className = 'ov-env';

    if (inst.workspace) {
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
    return envEl;
  }

  function renderTasksSection(inst) {
    const inProgress = inst.inProgress || [];
    if (inProgress.length === 0) return null;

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
        badge.status === 'ready_to_collect' ? ' is-attention-ready' : badge.status === 'stalled' ? ' is-attention-stalled' : ''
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
          state.preview && state.preview.source === 'overview' && state.preview.decisionKey === sumPreviewKey,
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
    return taskSec;
  }

  function renderSummariesSection(inst, nowMs) {
    const summaries = inst.recentSummaries || [];
    if (summaries.length === 0) return null;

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
      const shortName = sum.file.endsWith('.summary.md') ? sum.file.slice(0, -'.summary.md'.length) : sum.file;
      const firstLine = String(sum.preview || '').split(/\r?\n/).find((l) => l.trim()) || '';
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

      const teaserHtml = !isExpanded && teaser ? `<span class="ov-summary-teaser">${escHtml(teaser)}</span>` : '';
      const timeHtml = sumRelTime
        ? `<span class="ov-summary-time num" data-mtime-ms="${escHtml(sum.mtimeMs)}">${escHtml(sumRelTime)}</span>`
        : '';
      toggleBtn.innerHTML = `${CHEV_SVG}<span class="ov-summary-name num">${escHtml(shortName)}</span>${teaserHtml}${timeHtml}`;
      toggleBtn.addEventListener('click', () => callbacks.onToggleSummary(sumKey));
      rowEl.appendChild(toggleBtn);

      if (sum.reportFile) {
        const reportKey = `overview::${inst.name}::${sum.reportFile}`;
        const isActive = Boolean(
          state.preview && state.preview.source === 'overview' && state.preview.decisionKey === reportKey,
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
    return sumSec;
  }

  function renderEventsSection(inst, nowMs) {
    const recentEvents = Array.isArray(inst.recentEvents) ? inst.recentEvents.slice(0, 5) : [];
    if (recentEvents.length === 0) return null;

    const evSec = document.createElement('div');
    evSec.className = 'ov-section ov-events-section';
    const isEventsOpen = state.expandedEvents.has(inst.name);

    const toggleBtn = document.createElement('button');
    toggleBtn.type = 'button';
    toggleBtn.className = 'ov-events-toggle';
    toggleBtn.setAttribute('aria-expanded', isEventsOpen ? 'true' : 'false');
    toggleBtn.innerHTML = `${CHEV_SVG}<span>最近流转记录</span><span class="ov-events-count num">${recentEvents.length}</span>`;
    toggleBtn.addEventListener('click', () => callbacks.onToggleEvents(inst.name));
    evSec.appendChild(toggleBtn);

    if (isEventsOpen) {
      const ul = document.createElement('ul');
      ul.className = 'ov-events-list';
      for (const rawEv of recentEvents) {
        const ev = formatAuditEvent(rawEv, nowMs);
        const li = document.createElement('li');
        li.className = 'ov-event-item';
        const deliveryHtml = ev.deliveryLabel ? `<span class="ov-event-delivery">${escHtml(ev.deliveryLabel)}</span>` : '';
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
    return evSec;
  }

  function renderOverview() {
    $('triage-view').classList.add('hidden');
    $('empty-state').classList.add('hidden');
    $('queue-strip')?.classList.add('hidden');
    $('queue-popover')?.classList.add('hidden');

    $('overview-view').classList.remove('hidden');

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

    metaEl.textContent = `${data.totalInProgress || 0} 进行中 · ${data.totalMonitors || 0} 监听`;
    const instances = data.instances || [];

    if (healthSummaryEl) {
      let readyTotal = 0;
      let stalledTotal = 0;
      let nextReadyTotal = 0;
      for (const inst of instances) {
        readyTotal += inst.health?.readyToCollectCount || 0;
        stalledTotal += inst.health?.stalledCount || 0;
        nextReadyTotal += inst.health?.nextReadyCount || 0;
      }
      healthSummaryEl.textContent = '';
      const pills = [];
      if (readyTotal > 0) pills.push({ cls: 'is-ready', text: `${readyTotal} 待收菜` });
      if (stalledTotal > 0) pills.push({ cls: 'is-amber', text: `${stalledTotal} 疑似停滞` });
      if (nextReadyTotal > 0) pills.push({ cls: 'is-accent', text: `${nextReadyTotal} 可启动` });
      for (const p of pills) {
        const sp = document.createElement('span');
        sp.className = `ov-health-pill num ${p.cls}`;
        sp.textContent = p.text;
        healthSummaryEl.appendChild(sp);
      }
      healthSummaryEl.classList.toggle('hidden', pills.length === 0);
    }

    scrollEl.textContent = '';
    const container = document.createElement('div');
    container.className = 'overview-container';

    const pluginCards = state.pluginSlots?.overviewCards || [];
    if (instances.length === 0 && pluginCards.length === 0) {
      container.innerHTML = '<div class="ov-empty">当前范围下暂无活跃大管家实例</div>';
      scrollEl.appendChild(container);
      return;
    }

    for (const inst of instances) {
      const sec = document.createElement('section');
      sec.className = `ov-instance${inst.health?.needsAttention ? ' has-attention' : ''}`;
      sec.appendChild(renderInstanceHeader(inst, nowMs));

      if (inst.scope) {
        const scopeEl = document.createElement('div');
        scopeEl.className = 'ov-scope';
        scopeEl.textContent = inst.scope;
        scopeEl.title = inst.scope;
        sec.appendChild(scopeEl);
      }

      const envEl = renderEnvSection(inst);
      const taskEl = renderTasksSection(inst);
      const sumEl = renderSummariesSection(inst, nowMs);
      const evEl = renderEventsSection(inst, nowMs);

      if (envEl) sec.appendChild(envEl);
      if (taskEl) sec.appendChild(taskEl);
      if (sumEl) sec.appendChild(sumEl);
      if (evEl) sec.appendChild(evEl);

      if (!envEl && !taskEl && !sumEl && !evEl) {
        const quietEl = document.createElement('div');
        quietEl.className = 'ov-quiet';
        quietEl.textContent = '当前无在途任务';
        sec.appendChild(quietEl);
      }
      container.appendChild(sec);
    }

    const pluginHtml = renderOverviewPluginCardsHtml(pluginCards, { busyKey: state.pluginActionBusyKey });
    if (pluginHtml) {
      const pluginWrap = document.createElement('div');
      pluginWrap.id = 'overview-plugin-slots';
      pluginWrap.innerHTML = pluginHtml;
      bindPluginSlotInteractions(pluginWrap, {
        isInHost,
        onRunPluginAction: callbacks.onRunPluginAction,
        onOpenExternalUrl: callbacks.onOpenExternalUrl,
      });
      container.appendChild(pluginWrap);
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
      if (Number.isFinite(ms)) el.textContent = formatRelativeTime(ms, nowMs);
    }
  }

  return { renderOverview, refreshOverviewTimestamps };
}
