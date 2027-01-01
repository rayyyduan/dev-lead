/**
 * Frontend View Renderer — Linear-Style High-Density Collapsible Tree Overview.
 *
 * Features:
 *   - Compact toolbar: group by Status (default) or Instance, instance filter, status filter pills, expand/collapse all
 *   - Single-row tree table with 20px vertical indent guides, 6-state semantic dots, child progress pill (`2/4`),
 *     and clickable deep subtree alert bubbles (`⚡ N 待拍板`, `⚠ N 异常`) with auto-reveal
 *   - Reuses right-side `#wide-quicklook` drawer on row click/Enter/Space without losing scroll position
 *   - Preserves collapsed orphan reports, audit timeline, and plugin overview cards
 */

import { formatHarnessBadge, formatRelativeTime } from './format.js';
import { renderOverviewSecondarySections } from './overview-secondary.js';
import {
  buildLinearOverviewGroups,
  buildOverviewForest,
  buildSubtreeBubblePills,
  formatChildProgress,
  getStatusMeta,
  hasTaskException,
  resolveOverviewTaskState,
} from './overview-tree-model.js';
import { bindPluginSlotInteractions, renderOverviewPluginCardsHtml } from './render-plugin-slots.js';

const CHEV_SVG =
  '<svg class="ov-summary-chev" viewBox="0 0 12 12" aria-hidden="true">' +
  '<path d="M4.5 3L7.5 6L4.5 9" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"/>' +
  '</svg>';

const STATUS_FILTERS = Object.freeze([
  { key: 'active', label: '活跃' }, { key: 'needs_you', label: '待拍板' },
  { key: 'exception', label: '异常' }, { key: 'done', label: '已完成' }, { key: 'all', label: '全部' },
]);

export function createOverviewRenderer({ $, store, isInHost = false, callbacks }) {
  const { state } = store;
  let lastForest = null;
  let lastVisibleRows = [];

  const mkEl = (tag, className, text = '') => {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text) el.textContent = text;
    return el;
  };
  const isReportPreviewActive = (leadName, reportPath) =>
    Boolean(state.preview && state.preview.source === 'overview' && state.preview.decisionKey === `overview::${leadName}::${reportPath}`);

  function getOverviewContext() {
    if (!lastForest && state.overviewData) {
      lastForest = buildOverviewForest(state.overviewData, { instanceFilter: state.overviewInstanceFilter });
      const built = buildLinearOverviewGroups(lastForest, {
        groupBy: state.overviewGroupBy,
        statusFilter: state.overviewStatusFilter,
        expandedNodes: state.overviewExpandedNodes,
        collapsedNodes: state.overviewCollapsedNodes,
      });
      lastVisibleRows = built.visibleRows;
    }
    return { forest: lastForest, visibleRows: lastVisibleRows };
  }

  function renderToolbar(forest) {
    const bar = mkEl('div', 'ov-toolbar');
    const left = mkEl('div', 'ov-toolbar-left');
    const seg = mkEl('div', 'ov-seg');
    seg.setAttribute('role', 'group');
    seg.setAttribute('aria-label', '分组方式');
    for (const [mode, label] of [['status', '按状态'], ['instance', '按实例']]) {
      const btn = mkEl('button', `ov-seg-btn${state.overviewGroupBy === mode ? ' is-active' : ''}`, label);
      btn.type = 'button';
      btn.dataset.groupMode = mode;
      btn.setAttribute('aria-pressed', state.overviewGroupBy === mode ? 'true' : 'false');
      btn.addEventListener('click', () => callbacks.onSetOverviewGroupBy?.(mode));
      seg.appendChild(btn);
    }
    left.appendChild(seg);
    if (forest.instances.length > 1) {
      const sel = document.createElement('select');
      sel.id = 'ov-instance-filter';
      sel.className = 'ov-filter-select';
      sel.setAttribute('aria-label', '按实例筛选');
      const allOpt = document.createElement('option');
      allOpt.value = '';
      allOpt.textContent = '全部实例';
      sel.appendChild(allOpt);
      for (const inst of forest.instances) {
        const opt = document.createElement('option');
        opt.value = inst.name;
        opt.textContent = inst.role === 'meta' ? `${inst.name}（总管）` : inst.name;
        if (state.overviewInstanceFilter === inst.name) opt.selected = true;
        sel.appendChild(opt);
      }
      sel.addEventListener('change', () => callbacks.onSetOverviewInstanceFilter?.(sel.value));
      left.appendChild(sel);
    }
    const right = mkEl('div', 'ov-toolbar-right');
    for (const sf of STATUS_FILTERS) {
      const btn = mkEl('button', `ov-filter-pill${state.overviewStatusFilter === sf.key ? ' is-active' : ''}`, sf.label);
      btn.type = 'button';
      btn.dataset.statusFilter = sf.key;
      btn.setAttribute('aria-pressed', state.overviewStatusFilter === sf.key ? 'true' : 'false');
      btn.addEventListener('click', () => callbacks.onSetOverviewStatusFilter?.(sf.key));
      right.appendChild(btn);
    }
    const parentIds = [...forest.childrenById.keys()];
    if (parentIds.length > 0) {
      const allExpanded = parentIds.every((id) => state.overviewExpandedNodes.has(id) && !state.overviewCollapsedNodes.has(id));
      const toggleAllBtn = mkEl('button', 'ov-filter-pill', allExpanded ? '全部折叠' : '全部展开');
      toggleAllBtn.type = 'button';
      toggleAllBtn.addEventListener('click', () => (allExpanded ? callbacks.onCollapseAllOverview?.(parentIds) : callbacks.onExpandAllOverview?.(parentIds)));
      right.appendChild(toggleAllBtn);
    }
    bar.append(left, right);
    return bar;
  }

  function renderTreeRow(row, { groupKind, nowMs }) {
    const { node, depth, hasChildren, expanded } = row;
    const taskState = resolveOverviewTaskState(node);
    const stMeta = getStatusMeta(taskState);
    const isTerminal = taskState === 'done' || taskState === 'canceled';
    const isSelected = state.overviewFocusedTaskId === node.id;
    const isExc = hasTaskException(node);
    const dotTone = isExc ? 'danger' : (node.stateTone || stMeta.tone);

    const li = mkEl(
      'li',
      ['ov-tree-row', isSelected ? 'is-selected' : '', isTerminal ? 'is-terminal' : ''].filter(Boolean).join(' '),
    );
    li.dataset.taskId = node.id;
    li.dataset.state = taskState;
    li.dataset.depth = String(depth);
    li.setAttribute('role', 'treeitem');
    if (hasChildren) li.setAttribute('aria-expanded', expanded ? 'true' : 'false');

    const left = mkEl('div', 'ov-tree-left');

    // Indent vertical guide lines
    if (depth > 0) {
      const indent = mkEl('span', 'ov-tree-indent');
      indent.setAttribute('aria-hidden', 'true');
      for (let i = 0; i < depth; i += 1) {
        indent.appendChild(mkEl('span', 'ov-tree-guide'));
      }
      left.appendChild(indent);
    }

    // Fold chevron or spacer
    if (hasChildren) {
      const chevBtn = mkEl('button', 'ov-tree-chev-btn');
      chevBtn.type = 'button';
      chevBtn.setAttribute('aria-expanded', expanded ? 'true' : 'false');
      chevBtn.setAttribute('aria-label', expanded ? '收起子任务' : '展开子任务');
      chevBtn.innerHTML = CHEV_SVG;
      chevBtn.addEventListener('click', (e) => {
        e?.stopPropagation?.();
        callbacks.onToggleOverviewNode?.(node.id, !expanded);
      });
      left.appendChild(chevBtn);
    } else {
      const sp = mkEl('span', 'ov-tree-chev-spacer');
      sp.setAttribute('aria-hidden', 'true');
      left.appendChild(sp);
    }

    // 6-state semantic dot
    const dot = mkEl('span', `ov-state-dot is-${dotTone}`);
    dot.title = node.stateLabel || stMeta.label;
    dot.setAttribute('aria-hidden', 'true');
    left.appendChild(dot);

    // Code + Title
    const taskCode = String(node.taskId || '').trim();
    const title = String(node.title || '').trim() || taskCode;
    if (taskCode && taskCode !== title) {
      left.appendChild(mkEl('span', 'ov-tree-code num', taskCode));
    }
    const titleEl = mkEl('span', 'ov-tree-title', title);
    titleEl.title = String(node.fullTitle || title);
    left.appendChild(titleEl);

    // Instance chip (in status-group mode or for cross-instance child rows)
    const showLeadChip = groupKind === 'status' || (depth > 0 && node.breadcrumb?.length > 0 && node.breadcrumb[node.breadcrumb.length - 1]?.leadName !== node.leadName);
    if (showLeadChip && node.leadName) {
      left.appendChild(mkEl('span', 'ov-lead-chip', node.leadName));
    }

    // Child progress pill (e.g. 2/4)
    const prog = formatChildProgress(node.childStats);
    if (prog) {
      const pEl = mkEl('span', `ov-progress-pill num${prog.allDone ? ' is-done' : ''}`, prog.label);
      pEl.title = `子任务进度 ${prog.label} (${prog.pct}%)`;
      left.appendChild(pEl);
    }

    // Own key badges (max 1 concise inline badge if not redundant)
    const ownBadges = Array.isArray(node.badges) ? node.badges : [];
    for (const b of ownBadges.slice(0, 1)) {
      left.appendChild(mkEl('span', `ov-status-detail is-${b.tone || 'muted'}`, b.label));
    }

    // Deep subtree alert bubbles (click to auto-reveal deepest target)
    const bubbles = buildSubtreeBubblePills(node);
    for (const bp of bubbles) {
      const bBtn = mkEl('button', `ov-bubble-pill is-${bp.tone}`, bp.label);
      bBtn.type = 'button';
      bBtn.title = '点击展开直达对应子任务';
      bBtn.addEventListener('click', (e) => {
        e?.stopPropagation?.();
        if (bp.targetTaskId) callbacks.onRevealOverviewTask?.(bp.targetTaskId);
        else callbacks.onToggleOverviewNode?.(node.id, true);
      });
      left.appendChild(bBtn);
    }

    // Right column: updated time
    const right = mkEl('div', 'ov-tree-right');
    const refTimeMs = typeof node.updatedAtMs === 'number' && node.updatedAtMs > 0
      ? node.updatedAtMs : (typeof node.completedAtMs === 'number' && node.completedAtMs > 0 ? node.completedAtMs : null);
    const relTime = refTimeMs !== null ? formatRelativeTime(refTimeMs, nowMs) : '';
    if (relTime) {
      const timeEl = mkEl('span', 'ov-task-time num', relTime);
      timeEl.dataset.mtimeMs = String(refTimeMs);
      right.appendChild(timeEl);
    }

    li.append(left, right);
    li.addEventListener('click', () => callbacks.onSelectOverviewTask?.(node.id, { openDrawer: true }));
    return li;
  }

  function renderGroupSection(group, nowMs) {
    const sec = mkEl('section', 'ov-group');
    sec.dataset.groupKey = group.key;

    const head = mkEl('div', 'ov-group-head');
    const titleWrap = mkEl('div', 'ov-group-title-wrap');
    titleWrap.appendChild(mkEl('span', `ov-state-dot is-${group.tone || 'muted'}`));
    titleWrap.appendChild(mkEl('span', 'ov-group-title', group.label));
    if (group.kind === 'instance' && group.instance?.role === 'meta') {
      titleWrap.appendChild(mkEl('span', 'role-badge role-meta', '总管'));
    }
    if (group.kind === 'instance' && group.instance?.harness) {
      const hb = formatHarnessBadge(group.instance.harness);
      if (hb) titleWrap.appendChild(mkEl('span', `harness-badge harness-${hb.id}`, hb.label));
    }
    titleWrap.appendChild(mkEl('span', 'ov-group-count num', `${group.rootCount}`));
    head.appendChild(titleWrap);

    if (group.kind === 'instance' && group.instance) {
      const inst = group.instance;
      const acts = mkEl('div', 'ov-instance-actions');
      if (inst.pendingCount > 0) {
        const pBtn = mkEl('button', 'ov-pending-link num', `${inst.pendingCount} 项待拍板`);
        pBtn.type = 'button';
        pBtn.addEventListener('click', () => callbacks.onJumpToInstanceTriage?.(inst));
        acts.appendChild(pBtn);
      }
      if (inst.owner) {
        const cBtn = mkEl('button', 'ov-action-link', '看会话 ↗');
        cBtn.type = 'button';
        cBtn.addEventListener('click', () => callbacks.onFocusConversation?.({ leadName: inst.name, owner: inst.owner, title: '' }));
        acts.appendChild(cBtn);
      }
      if (acts.childElementCount > 0) head.appendChild(acts);
    }
    sec.appendChild(head);

    if (group.rows.length === 0) {
      sec.appendChild(mkEl('div', 'ov-quiet', '当前筛选下无任务'));
      return sec;
    }

    const ul = mkEl('ul', 'ov-tree-list');
    ul.setAttribute('role', 'tree');
    for (const row of group.rows) {
      ul.appendChild(renderTreeRow(row, { groupKind: group.kind, nowMs }));
    }
    sec.appendChild(ul);
    return sec;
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
      lastForest = null;
      lastVisibleRows = [];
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
      let ready = 0, stalled = 0, pendingDec = 0;
      for (const inst of instances) {
        ready += inst.health?.readyToCollectCount || 0;
        stalled += inst.health?.stalledCount || 0;
        pendingDec += inst.pendingCount || 0;
      }
      healthSummaryEl.textContent = '';
      const pills = [
        pendingDec > 0 && { cls: 'is-amber', text: `${pendingDec} 待拍板` },
        ready > 0 && { cls: 'is-ready', text: `${ready} 待核收` },
        stalled > 0 && { cls: 'is-amber', text: `${stalled} 疑似停滞` },
      ].filter(Boolean);
      for (const p of pills) healthSummaryEl.appendChild(mkEl('span', `ov-health-pill num ${p.cls}`, p.text));
      healthSummaryEl.classList.toggle('hidden', pills.length === 0);
    }

    const forest = buildOverviewForest(data, { instanceFilter: state.overviewInstanceFilter });
    const { groups, visibleRows } = buildLinearOverviewGroups(forest, {
      groupBy: state.overviewGroupBy,
      statusFilter: state.overviewStatusFilter,
      expandedNodes: state.overviewExpandedNodes,
      collapsedNodes: state.overviewCollapsedNodes,
    });
    lastForest = forest;
    lastVisibleRows = visibleRows;

    scrollEl.textContent = '';
    const container = mkEl('div', 'overview-container');
    const pluginCards = state.pluginSlots?.overviewCards || [];
    if (instances.length === 0 && pluginCards.length === 0) {
      container.innerHTML = '<div class="ov-empty">当前范围下暂无活跃大管家实例</div>';
      scrollEl.appendChild(container);
      return;
    }

    container.appendChild(renderToolbar(forest));

    if (groups.length === 0) container.appendChild(mkEl('div', 'ov-empty', '当前筛选条件下暂无匹配任务'));
    else for (const group of groups) container.appendChild(renderGroupSection(group, nowMs));
    for (const secNode of renderOverviewSecondarySections(instances, { state, nowMs, callbacks, isReportPreviewActive })) {
      container.appendChild(secNode);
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
    if (visibleRows.length > 0) {
      const kbdHint = mkEl('div', 'ov-kbd-hint');
      kbdHint.innerHTML = '<span><kbd>j</kbd>/<kbd>k</kbd> 移动</span><span><kbd>→</kbd>/<kbd>←</kbd> 展开/折叠</span><span><kbd>Enter</kbd> 详情抽屉</span><span><kbd>Esc</kbd> 关闭</span>';
      container.appendChild(kbdHint);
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

  return { renderOverview, refreshOverviewTimestamps, getOverviewContext };
}
