/**
 * Frontend View Renderer — Task-Centric Overview Checklist,
 * Status Pills, Expandable Reports, Collapsed Orphan Reports & Audit Timeline.
 */

import {
  escHtml, formatAuditEvent, formatHarnessBadge, formatHealthBadge, formatRelativeTime, stripMarkdownInline,
} from './format.js';
import { bindPluginSlotInteractions, renderOverviewPluginCardsHtml } from './render-plugin-slots.js';

const CHEV_SVG =
  '<svg class="ov-summary-chev" viewBox="0 0 12 12" aria-hidden="true">' +
  '<path d="M4.5 3L7.5 6L4.5 9" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"/>' +
  '</svg>';
const cleanPlainSummary = (preview) =>
  String(preview || '').split(/\r?\n/).map((line) => stripMarkdownInline(line)).filter(Boolean).join('\n');
const stripSummaryExt = (name) =>
  String(name || '').endsWith('.summary.md') ? name.slice(0, -'.summary.md'.length) : String(name || '');

function normalizeLegacyTasks(inst) {
  if (Array.isArray(inst?.tasks)) return inst.tasks;
  return (Array.isArray(inst?.inProgress) ? inst.inProgress : []).map((t, idx) => {
    const badge = formatHealthBadge(t);
    const shortTitle = String(t.shortTitle || '').trim();
    const rawTitle = String(t.title || '').trim() || String(t.taskId || t.code || t.id || '');
    const life = String(t.lifecycleState || 'running').trim().toLowerCase();
    let [st, lbl, tone, det] = ['in_progress', '处理中', 'active', ''];
    if (life === 'failed') [st, lbl, tone, det] = ['failed', '失败', 'danger', ''];
    else if (life === 'cancelled') [st, lbl, tone, det] = ['cancelled', '已取消', 'muted', ''];
    else if (badge.status === 'ready_to_collect' || life === 'awaiting_review') [st, lbl, tone, det] = ['needs_attention', '待确认', 'ready', '待验收'];
    else if (badge.status === 'blocked') [st, lbl, tone, det] = ['needs_attention', '待确认', 'amber', badge.label || '等待前置'];
    else if (life === 'waiting_decision') [st, lbl, tone, det] = ['needs_attention', '待确认', 'amber', '待拍板'];
    else if (life === 'waiting_external') [st, lbl, tone, det] = ['needs_attention', '待确认', 'amber', '等外部回复'];
    else if (life === 'captured' || life === 'queued') [st, lbl, tone, det] = ['todo', '未处理', 'muted', badge.status === 'next_ready' ? '可启动' : ''];
    else if (badge.status === 'stalled') [st, lbl, tone, det] = ['needs_attention', '待确认', 'amber', badge.label || '疑似停滞'];
    return {
      id: t.id || t.taskId || `legacy-${idx}`, taskId: t.taskId || t.code || t.id || '',
      title: shortTitle || rawTitle, fullTitle: shortTitle && rawTitle !== shortTitle ? rawTitle : null,
      displayStatus: st, displayStatusLabel: lbl, displayStatusTone: tone, displayStatusDetail: det,
      status: 'active', lifecycleState: life, updatedAtMs: typeof t.startedMs === 'number' ? t.startedMs : 0,
      completedAtMs: null, modelTier: t.modelTier || null, sublines: Array.isArray(t.sublines) ? t.sublines : [],
      summaryFile: badge.summaryFile || t.summaryPath || null, latestSummary: null, reports: [],
    };
  });
}

function getTaskPrimaryReportAction(task) {
  const latest = task?.latestSummary || null;
  if (task?.displayStatusDetail === '待验收' && task?.summaryFile) return { path: task.summaryFile, label: '看简报', isReady: true };
  if (latest?.reportFile) return { path: latest.reportFile, label: '看详报', isReady: false };
  if (latest?.file) return { path: `reports/${latest.file}`, label: '看简报', isReady: false };
  return task?.summaryFile ? { path: task.summaryFile, label: '看简报', isReady: task?.displayStatusTone === 'ready' } : null;
}

function formatTaskHeaderCounts(tasks, completedTaskCount) {
  const c = { needs_attention: 0, in_progress: 0, todo: 0, failed: 0, done: 0, cancelled: 0 };
  for (const t of tasks) if (Object.prototype.hasOwnProperty.call(c, t.displayStatus)) c[t.displayStatus] += 1;
  const doneTotal = typeof completedTaskCount === 'number' && completedTaskCount >= 0 ? completedTaskCount : c.done;
  return [
    c.needs_attention > 0 && `${c.needs_attention} 待确认`, c.in_progress > 0 && `${c.in_progress} 处理中`,
    c.todo > 0 && `${c.todo} 未处理`, c.failed > 0 && `${c.failed} 失败`,
    doneTotal > 0 && `${doneTotal} 已完成`, c.cancelled > 0 && `${c.cancelled} 已取消`,
  ].filter(Boolean).join(' · ');
}

export function createOverviewRenderer({ $, store, isInHost = false, callbacks }) {
  const { state } = store;
  const mkEl = (tag, className, text = '') => {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text) el.textContent = text;
    return el;
  };
  const isReportPreviewActive = (leadName, reportPath) =>
    Boolean(state.preview && state.preview.source === 'overview' && state.preview.decisionKey === `overview::${leadName}::${reportPath}`);

  function renderInstanceHeader(inst, nowMs) {
    const head = mkEl('div', 'ov-instance-head');
    const ident = mkEl('div', 'ov-instance-ident');
    ident.appendChild(mkEl('span', 'ov-instance-name', inst.name));
    if (inst.role === 'meta') ident.appendChild(mkEl('span', 'role-badge role-meta', '总管'));
    const hb = formatHarnessBadge(inst.harness);
    if (hb) ident.appendChild(mkEl('span', `harness-badge harness-${hb.id}`, hb.label));
    if (inst.isCurrent) ident.appendChild(mkEl('span', 'ov-badge-current', '当前'));

    const relText = formatRelativeTime(inst.stateMtimeMs, nowMs) || inst.updatedAt || '';
    if (relText) {
      const updEl = mkEl('span', 'ov-updated num', relText);
      if (typeof inst.stateMtimeMs === 'number' && Number.isFinite(inst.stateMtimeMs)) updEl.dataset.mtimeMs = String(inst.stateMtimeMs);
      if (inst.updatedAt) updEl.title = `更新时间：${inst.updatedAt}`;
      ident.appendChild(updEl);
    }
    head.appendChild(ident);

    const actions = mkEl('div', 'ov-instance-actions');
    if (inst.pendingCount > 0) {
      const btn = mkEl('button', 'ov-pending-link num', `${inst.pendingCount} 项待拍板`);
      btn.type = 'button';
      btn.addEventListener('click', () => callbacks.onJumpToInstanceTriage(inst));
      actions.appendChild(btn);
    }
    if (inst.owner) {
      const btn = mkEl('button', 'ov-action-link', '看会话 ↗');
      btn.type = 'button';
      btn.addEventListener('click', () => callbacks.onFocusConversation({ leadName: inst.name, owner: inst.owner, title: '' }));
      actions.appendChild(btn);
    }
    if (actions.childElementCount > 0) head.appendChild(actions);
    return head;
  }

  function renderEnvSection(inst) {
    const monitors = inst.monitors || [];
    if (!inst.workspace && monitors.length === 0) return null;
    const envEl = mkEl('div', 'ov-env');
    if (inst.workspace) {
      const wsRow = mkEl('div', 'ov-workspace');
      wsRow.title = inst.workspace;
      wsRow.innerHTML = `<span class="ov-env-label">目录</span><span class="ov-workspace-path">${escHtml(inst.workspace)}</span>`;
      envEl.appendChild(wsRow);
    }
    if (monitors.length > 0) {
      const monWrap = mkEl('div', 'ov-monitors');
      for (const mon of monitors) {
        const row = mkEl('div', 'ov-monitor-item');
        row.innerHTML = `<span class="ov-monitor-dot" aria-hidden="true"></span><span>${escHtml(mon)}</span>`;
        monWrap.appendChild(row);
      }
      envEl.appendChild(monWrap);
    }
    return envEl;
  }

  function renderTaskDetails(inst, task) {
    const details = mkEl('div', 'ov-task-details');
    const fullTitle = String(task.fullTitle || '').trim();
    const title = String(task.title || '').trim();
    if (fullTitle && fullTitle !== title) details.appendChild(mkEl('div', 'ov-task-detail-full', fullTitle));
    const sublines = Array.isArray(task.sublines) ? task.sublines.filter((s) => String(s || '').trim()) : [];
    if (sublines.length > 0) {
      const subBox = mkEl('div', 'ov-task-detail-sublines');
      for (const line of sublines) subBox.appendChild(mkEl('div', 'ov-task-detail-subline', String(line)));
      details.appendChild(subBox);
    }
    if (task.latestSummary) {
      const plain = cleanPlainSummary(task.latestSummary.preview) || String(task.latestSummary.cleanPreview || '').trim();
      details.appendChild(mkEl('div', 'ov-task-detail-summary', plain || '（空简报）'));
    }
    const reports = Array.isArray(task.reports) ? task.reports : [];
    if (reports.length > 1) {
      const pillRow = mkEl('div', 'ov-task-report-pills');
      for (const rep of reports) {
        const targetPath = rep.reportFile || (rep.file ? `reports/${rep.file}` : '');
        if (!targetPath) continue;
        const shortName = stripSummaryExt(rep.file) || targetPath.split('/').pop();
        const pillBtn = mkEl('button', `ov-task-report-pill num${isReportPreviewActive(inst.name, targetPath) ? ' is-active' : ''}`, shortName);
        pillBtn.type = 'button';
        pillBtn.title = `打开 ${targetPath}`;
        pillBtn.addEventListener('click', () => callbacks.onOpenOverviewReport({
          leadName: inst.name, reportPath: targetPath,
          title: `${inst.name} · ${shortName}${title ? ` · ${title}` : ''}`,
          label: targetPath.split('/').pop() || '详报',
        }));
        pillRow.appendChild(pillBtn);
      }
      if (pillRow.childElementCount > 0) details.appendChild(pillRow);
    }
    return details;
  }

  function renderTasksSection(inst, nowMs) {
    const tasks = normalizeLegacyTasks(inst);
    if (tasks.length === 0) return null;

    const taskSec = mkEl('div', 'ov-section');
    const head = mkEl('div', 'ov-section-head');
    head.appendChild(mkEl('span', 'ov-section-label', '任务'));
    const countText = formatTaskHeaderCounts(tasks, inst.completedTaskCount);
    if (countText) head.appendChild(mkEl('span', 'ov-section-counts num', countText));
    taskSec.appendChild(head);

    const ul = mkEl('ul', 'ov-task-list');
    let seenActive = false;
    let dividerInserted = false;

    for (const task of tasks) {
      const isDoneGroup = task.displayStatus === 'done' || task.displayStatus === 'cancelled';
      if (!isDoneGroup) seenActive = true;
      else if (seenActive && !dividerInserted) {
        const divLi = mkEl('li', 'ov-task-divider');
        divLi.setAttribute('aria-hidden', 'true');
        ul.appendChild(divLi);
        dividerInserted = true;
      }

      const taskKey = `${inst.name}::${task.id || task.taskId}`;
      const reports = (Array.isArray(task.reports) ? task.reports : []).filter((r) => r && (r.reportFile || r.file));
      const sublines = Array.isArray(task.sublines) ? task.sublines.filter((s) => String(s || '').trim()) : [];
      const fullTitle = String(task.fullTitle || '').trim();
      const title = String(task.title || '').trim() || String(task.taskId || '');
      const hasDetails = Boolean((fullTitle && fullTitle !== title) || sublines.length > 0 || task.latestSummary || reports.length > 1);
      const isExpanded = hasDetails && state.expandedTasks.has(taskKey);
      const tone = String(task.displayStatusTone || 'muted');
      const statusDetail = String(task.displayStatusDetail || '').trim();

      const rowCls = [
        'ov-task-row', `is-tone-${tone}`,
        task.displayStatus === 'needs_attention' ? `is-attention-${tone === 'ready' ? 'ready' : 'amber'}` : '',
        task.displayStatus === 'failed' ? 'is-attention-danger' : '',
        isDoneGroup ? 'is-done' : '', isExpanded ? 'is-expanded' : '',
      ].filter(Boolean).join(' ');
      const li = mkEl('li', rowCls);
      li.dataset.displayStatus = String(task.displayStatus || '');

      const line = mkEl('div', 'ov-task-line');
      const toggleEl = hasDetails ? mkEl('button', 'ov-task-toggle') : mkEl('div', 'ov-task-toggle is-static');
      if (hasDetails) {
        toggleEl.type = 'button';
        toggleEl.setAttribute('aria-expanded', isExpanded ? 'true' : 'false');
        toggleEl.addEventListener('click', () => callbacks.onToggleTask?.(taskKey));
      }
      if (fullTitle) toggleEl.title = fullTitle;

      const chevHtml = hasDetails ? CHEV_SVG : '<span class="ov-task-chev-spacer" aria-hidden="true"></span>';
      const detailHtml = statusDetail ? `<span class="ov-status-detail is-${escHtml(tone)}">${escHtml(statusDetail)}</span>` : '';
      const flashHtml = task.modelTier === 'flash' ? '<span class="ov-tag-flash">flash</span>' : '';
      toggleEl.innerHTML =
        `${chevHtml}<span class="ov-status-pill is-${escHtml(tone)}">${escHtml(String(task.displayStatusLabel || '处理中'))}</span>` +
        `<span class="ov-task-title">${escHtml(title)}</span>${detailHtml}${flashHtml}`;
      line.appendChild(toggleEl);

      const right = mkEl('div', 'ov-task-right');
      const taskCode = String(task.taskId || '').trim();
      if (taskCode && taskCode !== title) right.appendChild(mkEl('span', 'ov-task-code num', taskCode));
      const refTimeMs = typeof task.updatedAtMs === 'number' && task.updatedAtMs > 0
        ? task.updatedAtMs : (typeof task.completedAtMs === 'number' && task.completedAtMs > 0 ? task.completedAtMs : null);
      const relTime = refTimeMs !== null ? formatRelativeTime(refTimeMs, nowMs) : '';
      if (relTime) {
        const timeEl = mkEl('span', 'ov-task-time num', relTime);
        timeEl.dataset.mtimeMs = String(refTimeMs);
        right.appendChild(timeEl);
      }

      const primary = getTaskPrimaryReportAction(task);
      if (primary) {
        const btnCls = `ov-task-report-btn${primary.isReady ? ' is-ready' : ''}${isReportPreviewActive(inst.name, primary.path) ? ' is-active' : ''}`;
        const repBtn = mkEl('button', btnCls, primary.label);
        repBtn.type = 'button';
        repBtn.title = `打开 ${primary.path}`;
        repBtn.addEventListener('click', () => callbacks.onOpenOverviewReport({
          leadName: inst.name, reportPath: primary.path,
          title: `${inst.name} · ${[taskCode, title].filter(Boolean).join(' · ')}`,
          label: primary.path.split('/').pop() || primary.label,
        }));
        right.appendChild(repBtn);
      }
      if (right.childElementCount > 0) line.appendChild(right);
      li.appendChild(line);
      if (isExpanded) li.appendChild(renderTaskDetails(inst, task));
      ul.appendChild(li);
    }
    taskSec.appendChild(ul);
    return taskSec;
  }

  function renderOrphanSummariesSection(inst, nowMs) {
    const orphans = Array.isArray(inst.orphanSummaries)
      ? inst.orphanSummaries
      : (!Array.isArray(inst.tasks) && Array.isArray(inst.recentSummaries) ? inst.recentSummaries : []);
    if (orphans.length === 0) return null;

    const sec = mkEl('div', 'ov-section ov-orphans-section');
    const isOpen = state.expandedOrphans.has(inst.name);
    const toggleBtn = mkEl('button', 'ov-events-toggle ov-orphans-toggle');
    toggleBtn.type = 'button';
    toggleBtn.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
    toggleBtn.innerHTML = `${CHEV_SVG}<span>其他未归属报告</span><span class="ov-events-count num">(${orphans.length})</span>`;
    toggleBtn.addEventListener('click', () => callbacks.onToggleOrphans?.(inst.name));
    sec.appendChild(toggleBtn);
    if (!isOpen) return sec;

    const listEl = mkEl('div', 'ov-summary-list ov-orphans-list');
    for (const sum of orphans) {
      const sumKey = `${inst.name}::${sum.file}`;
      const isExpanded = state.expandedSummaries.has(sumKey);
      const shortName = stripSummaryExt(sum.file);
      const sumTitle = String(sum.shortTitle || sum.taskTitle || '').trim();
      const firstLine = String(sum.preview || '').split(/\r?\n/).find((l) => l.trim()) || '';
      const teaser = String(sum.cleanPreview || '').trim() || stripMarkdownInline(firstLine);
      const sumRelTime = formatRelativeTime(sum.mtimeMs, nowMs);

      const itemEl = mkEl('div', 'ov-summary-item');
      const rowEl = mkEl('div', 'ov-summary-row');
      const rowToggle = mkEl('button', 'ov-summary-toggle');
      rowToggle.type = 'button';
      rowToggle.setAttribute('aria-expanded', isExpanded ? 'true' : 'false');
      rowToggle.title = sumTitle ? `${shortName} · ${sumTitle}` : sum.file;
      rowToggle.innerHTML =
        `${CHEV_SVG}<span class="ov-summary-name num${sumTitle ? ' has-title' : ''}">${escHtml(shortName)}</span>` +
        (sumTitle ? `<span class="ov-summary-title">${escHtml(sumTitle)}</span>` : '') +
        (!isExpanded && teaser && teaser !== sumTitle ? `<span class="ov-summary-teaser">${escHtml(teaser)}</span>` : '') +
        (sumRelTime ? `<span class="ov-summary-time num" data-mtime-ms="${escHtml(sum.mtimeMs)}">${escHtml(sumRelTime)}</span>` : '');
      rowToggle.addEventListener('click', () => callbacks.onToggleSummary?.(sumKey));
      rowEl.appendChild(rowToggle);

      if (sum.reportFile) {
        const repBtn = mkEl('button', `ov-report-btn${isReportPreviewActive(inst.name, sum.reportFile) ? ' is-active' : ''}`, '看详报');
        repBtn.type = 'button';
        repBtn.addEventListener('click', () => callbacks.onOpenOverviewReport({
          leadName: inst.name, reportPath: sum.reportFile,
          title: sumTitle ? `${inst.name} · ${shortName} · ${sumTitle}` : `${inst.name} · ${shortName}`,
          label: sum.reportFile.split('/').pop() || '详报',
        }));
        rowEl.appendChild(repBtn);
      }
      itemEl.appendChild(rowEl);
      if (isExpanded) itemEl.appendChild(mkEl('div', 'ov-summary-preview', cleanPlainSummary(sum.preview) || '（空简报）'));
      listEl.appendChild(itemEl);
    }
    sec.appendChild(listEl);
    return sec;
  }

  function renderEventsSection(inst, nowMs) {
    const recentEvents = Array.isArray(inst.recentEvents) ? inst.recentEvents.slice(0, 5) : [];
    if (recentEvents.length === 0) return null;
    const evSec = mkEl('div', 'ov-section ov-events-section');
    const isEventsOpen = state.expandedEvents.has(inst.name);
    const toggleBtn = mkEl('button', 'ov-events-toggle');
    toggleBtn.type = 'button';
    toggleBtn.setAttribute('aria-expanded', isEventsOpen ? 'true' : 'false');
    toggleBtn.innerHTML = `${CHEV_SVG}<span>最近流转记录</span><span class="ov-events-count num">${recentEvents.length}</span>`;
    toggleBtn.addEventListener('click', () => callbacks.onToggleEvents(inst.name));
    evSec.appendChild(toggleBtn);
    if (isEventsOpen) {
      const ul = mkEl('ul', 'ov-events-list');
      for (const rawEv of recentEvents) {
        const ev = formatAuditEvent(rawEv, nowMs);
        const li = mkEl('li', 'ov-event-item');
        li.innerHTML =
          `<span class="ov-event-action is-${escHtml(ev.tone)}">${escHtml(ev.action)}</span>` +
          `<span class="ov-event-detail">${escHtml(ev.detail || '—')}</span>` +
          (ev.deliveryLabel ? `<span class="ov-event-delivery">${escHtml(ev.deliveryLabel)}</span>` : '') +
          (ev.timeLabel ? `<span class="ov-event-time num"${ev.ts !== null ? ` data-mtime-ms="${escHtml(ev.ts)}"` : ''}>${escHtml(ev.timeLabel)}</span>` : '');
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
      if (healthSummaryEl) { healthSummaryEl.textContent = ''; healthSummaryEl.classList.add('hidden'); }
      scrollEl.innerHTML = '<div class="overview-container"><div class="ov-empty">正在加载任务状态…</div></div>';
      return;
    }

    const instances = data.instances || [];
    const totalCompleted = instances.reduce((sum, i) => sum + (Number(i.completedTaskCount) || 0), 0);
    metaEl.textContent = [
      `${data.totalInProgress || 0} 在途`,
      totalCompleted > 0 && `${totalCompleted} 已完成`,
      data.totalMonitors > 0 && `${data.totalMonitors} 监听`,
    ].filter(Boolean).join(' · ');

    if (healthSummaryEl) {
      let ready = 0, stalled = 0, nextReady = 0;
      for (const inst of instances) {
        ready += inst.health?.readyToCollectCount || 0;
        stalled += inst.health?.stalledCount || 0;
        nextReady += inst.health?.nextReadyCount || 0;
      }
      healthSummaryEl.textContent = '';
      const pills = [
        ready > 0 && { cls: 'is-ready', text: `${ready} 待验收` },
        stalled > 0 && { cls: 'is-amber', text: `${stalled} 疑似停滞` },
        nextReady > 0 && { cls: 'is-accent', text: `${nextReady} 可启动` },
      ].filter(Boolean);
      for (const p of pills) healthSummaryEl.appendChild(mkEl('span', `ov-health-pill num ${p.cls}`, p.text));
      healthSummaryEl.classList.toggle('hidden', pills.length === 0);
    }

    scrollEl.textContent = '';
    const container = mkEl('div', 'overview-container');
    const pluginCards = state.pluginSlots?.overviewCards || [];
    if (instances.length === 0 && pluginCards.length === 0) {
      container.innerHTML = '<div class="ov-empty">当前范围下暂无活跃大管家实例</div>';
      scrollEl.appendChild(container);
      return;
    }

    for (const inst of instances) {
      const sec = mkEl('section', `ov-instance${inst.health?.needsAttention ? ' has-attention' : ''}`);
      sec.appendChild(renderInstanceHeader(inst, nowMs));
      if (inst.scope) {
        const scopeEl = mkEl('div', 'ov-scope', inst.scope);
        scopeEl.title = inst.scope;
        sec.appendChild(scopeEl);
      }
      const blocks = [renderEnvSection(inst), renderTasksSection(inst, nowMs), renderOrphanSummariesSection(inst, nowMs), renderEventsSection(inst, nowMs)].filter(Boolean);
      if (blocks.length > 0) for (const b of blocks) sec.appendChild(b);
      else sec.appendChild(mkEl('div', 'ov-quiet', '暂无任务记录'));
      container.appendChild(sec);
    }

    const pluginHtml = renderOverviewPluginCardsHtml(pluginCards, { busyKey: state.pluginActionBusyKey });
    if (pluginHtml) {
      const pluginWrap = mkEl('div');
      pluginWrap.id = 'overview-plugin-slots';
      pluginWrap.innerHTML = pluginHtml;
      bindPluginSlotInteractions(pluginWrap, {
        isInHost, onRunPluginAction: callbacks.onRunPluginAction, onOpenExternalUrl: callbacks.onOpenExternalUrl,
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
