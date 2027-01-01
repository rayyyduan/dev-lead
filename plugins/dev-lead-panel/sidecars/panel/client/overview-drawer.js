/**
 * Frontend Overview Task Detail Drawer — Renders rich Linear-style task details
 * inside the reused right-side `#wide-quicklook` (or narrow overlay) pane without
 * navigating away or losing tree scroll position.
 */

import { escHtml, formatRelativeTime, stripMarkdownInline } from './format.js';
import {
  buildSubtreeBubblePills,
  collectAncestorIds,
  formatChildProgress,
  getStatusMeta,
  resolveOverviewTaskState,
} from './overview-tree-model.js';

const cleanSummaryText = (raw) =>
  String(raw || '').split(/\r?\n/).map((line) => stripMarkdownInline(line)).filter(Boolean).join('\n');

const stripSummaryExt = (name) =>
  String(name || '').endsWith('.summary.md') ? name.slice(0, -'.summary.md'.length) : String(name || '');

export function renderTaskDrawerContent({
  bodyEl,
  controlsEl,
  labelEl,
  task,
  forest,
  nowMs = Date.now(),
  callbacks = {},
}) {
  if (!bodyEl || !task) return;

  const taskState = resolveOverviewTaskState(task);
  const stMeta = getStatusMeta(taskState);
  const code = String(task.taskId || task.id || '').trim();
  const title = String(task.title || '').trim() || code;
  const fullTitle = String(task.fullTitle || '').trim();

  if (labelEl) {
    labelEl.textContent = code && code !== title ? `${code} · ${title}` : title;
    labelEl.title = fullTitle || title;
  }

  if (controlsEl) {
    controlsEl.textContent = '';
    if (task.owner) {
      const convBtn = document.createElement('button');
      convBtn.type = 'button';
      convBtn.className = 'ql-ctrl-btn';
      convBtn.textContent = '看会话 ↗';
      convBtn.addEventListener('click', () => {
        callbacks.onFocusConversation?.({
          leadName: task.leadName,
          owner: task.owner,
          title,
        });
      });
      controlsEl.appendChild(convBtn);
    }
  }

  bodyEl.textContent = '';
  bodyEl.className = 'ql-body is-task-drawer';

  const wrap = document.createElement('div');
  wrap.className = 'td-wrap';

  // 1. Breadcrumb path (ancestors -> current)
  const crumbs = Array.isArray(task.breadcrumb) ? task.breadcrumb : [];
  if (crumbs.length > 0) {
    const nav = document.createElement('nav');
    nav.className = 'td-breadcrumb';
    nav.setAttribute('aria-label', '父子路径');
    crumbs.forEach((anc) => {
      const ancLabel = anc.code ? `${anc.code} ${anc.title}` : anc.title;
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'td-crumb-btn';
      btn.textContent = ancLabel;
      btn.title = `查看父任务：${ancLabel}`;
      btn.addEventListener('click', () => callbacks.onSelectOverviewTask?.(anc.id, { openDrawer: true }));
      nav.appendChild(btn);
      const sep = document.createElement('span');
      sep.className = 'td-crumb-sep';
      sep.textContent = '›';
      sep.setAttribute('aria-hidden', 'true');
      nav.appendChild(sep);
    });
    const cur = document.createElement('span');
    cur.className = 'td-crumb-current';
    cur.textContent = code || title;
    nav.appendChild(cur);
    wrap.appendChild(nav);
  }

  // 2. Title & Meta header
  const head = document.createElement('div');
  head.className = 'td-head';
  const h2 = document.createElement('h2');
  h2.className = 'td-title';
  h2.textContent = fullTitle && fullTitle !== title ? fullTitle : title;
  head.appendChild(h2);

  const metaRow = document.createElement('div');
  metaRow.className = 'td-meta-row';
  const stateLabel = String(task.stateLabel || stMeta.label);
  const stateTone = String(task.stateTone || stMeta.tone);
  const relTime = task.updatedAtMs ? formatRelativeTime(task.updatedAtMs, nowMs) : '';
  metaRow.innerHTML =
    `<span class="ov-status-pill is-${escHtml(stateTone)}">${escHtml(stateLabel)}</span>` +
    (code ? `<span class="td-code num">${escHtml(code)}</span>` : '') +
    `<span class="td-lead-pill">${escHtml(task.leadName)}</span>` +
    `<span class="td-version num">v${escHtml(task.version || 1)}</span>` +
    (relTime ? `<span class="td-time num">${escHtml(relTime)}</span>` : '');
  head.appendChild(metaRow);

  if (task.stateNote) {
    const noteEl = document.createElement('div');
    noteEl.className = 'td-state-note';
    noteEl.textContent = task.stateNote;
    head.appendChild(noteEl);
  }

  const badges = Array.isArray(task.badges) ? task.badges : [];
  const bubbles = buildSubtreeBubblePills(task);
  if (badges.length > 0 || bubbles.length > 0) {
    const badgeBar = document.createElement('div');
    badgeBar.className = 'td-badges';
    for (const b of badges) {
      const sp = document.createElement('span');
      sp.className = `ov-status-detail is-${b.tone || 'muted'}`;
      sp.textContent = b.label;
      badgeBar.appendChild(sp);
    }
    for (const bp of bubbles) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = `ov-bubble-pill is-${bp.tone}`;
      btn.textContent = bp.label;
      btn.addEventListener('click', () => {
        if (bp.targetTaskId) callbacks.onRevealOverviewTask?.(bp.targetTaskId);
      });
      badgeBar.appendChild(btn);
    }
    head.appendChild(badgeBar);
  }
  wrap.appendChild(head);

  // 3. Direct pending decision CTA
  if (task.pendingDecisionId) {
    const decBox = document.createElement('div');
    decBox.className = 'td-decision-banner';
    const decKey = `${task.leadName}::${task.pendingDecisionId}`;
    decBox.innerHTML =
      `<div class="td-decision-copy">` +
      `<span class="td-decision-tag">待拍板</span>` +
      `<span class="td-decision-text">关联拍板 <strong class="num">${escHtml(task.pendingDecisionId)}</strong> 正在等待决定</span>` +
      `</div>`;
    const goBtn = document.createElement('button');
    goBtn.type = 'button';
    goBtn.className = 'td-decision-btn';
    goBtn.textContent = '去拍板 →';
    goBtn.addEventListener('click', () => {
      callbacks.onJumpToTaskDecision?.(decKey, task.leadName);
    });
    decBox.appendChild(goBtn);
    wrap.appendChild(decBox);
  }

  // 4. Child subtasks list + progress bar
  const directChildren = forest?.childrenById?.get(task.id) || [];
  const prog = formatChildProgress(task.childStats);
  if (directChildren.length > 0 || prog) {
    const sec = document.createElement('section');
    sec.className = 'td-section';
    const secHead = document.createElement('div');
    secHead.className = 'td-section-head';
    secHead.innerHTML =
      `<span class="td-section-title">子任务</span>` +
      (prog ? `<span class="td-progress-meta num">${escHtml(prog.label)} · ${prog.pct}%</span>` : '');
    sec.appendChild(secHead);

    if (prog) {
      const bar = document.createElement('div');
      bar.className = 'td-progress-track';
      bar.innerHTML = `<div class="td-progress-fill${prog.allDone ? ' is-done' : ''}" style="width:${prog.pct}%"></div>`;
      sec.appendChild(bar);
    }

    if (directChildren.length > 0) {
      const ul = document.createElement('ul');
      ul.className = 'td-child-list';
      for (const ch of directChildren) {
        const chState = resolveOverviewTaskState(ch);
        const chMeta = getStatusMeta(chState);
        const chProg = formatChildProgress(ch.childStats);
        const li = document.createElement('li');
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = `td-child-row${chState === 'done' || chState === 'canceled' ? ' is-terminal' : ''}`;
        const chCode = ch.taskId && ch.taskId !== ch.title ? `<span class="td-child-code num">${escHtml(ch.taskId)}</span>` : '';
        const crossLead = ch.leadName && ch.leadName !== task.leadName
          ? `<span class="td-child-lead">${escHtml(ch.leadName)}</span>` : '';
        const chProgHtml = chProg ? `<span class="ov-progress-pill num">${escHtml(chProg.label)}</span>` : '';
        btn.innerHTML =
          `<span class="ov-state-dot is-${escHtml(chMeta.tone)}" aria-hidden="true"></span>` +
          chCode +
          `<span class="td-child-title">${escHtml(ch.title || ch.taskId)}</span>` +
          crossLead + chProgHtml;
        btn.addEventListener('click', () => callbacks.onRevealOverviewTask?.(ch.id));
        li.appendChild(btn);
        ul.appendChild(li);
      }
      sec.appendChild(ul);
    } else if (prog) {
      const note = document.createElement('div');
      note.className = 'td-muted-note';
      note.textContent = '子任务归属其他筛选范围，切换至「全部实例」可展开查看';
      sec.appendChild(note);
    }
    wrap.appendChild(sec);
  }

  // 5. Latest summary & reports
  const reports = Array.isArray(task.reports) ? task.reports.filter((r) => r && (r.reportFile || r.file)) : [];
  if (task.latestSummary || task.summaryFile || reports.length > 0) {
    const sec = document.createElement('section');
    sec.className = 'td-section';
    const secHead = document.createElement('div');
    secHead.className = 'td-section-head';
    secHead.innerHTML = '<span class="td-section-title">简报与详报</span>';
    sec.appendChild(secHead);

    if (task.latestSummary) {
      const plain = cleanSummaryText(task.latestSummary.preview) || String(task.latestSummary.cleanPreview || '').trim();
      const box = document.createElement('div');
      box.className = 'td-summary-box';
      box.textContent = plain || '（空简报）';
      sec.appendChild(box);
    }

    const actions = document.createElement('div');
    actions.className = 'td-report-actions';
    const seenPaths = new Set();
    const openRep = (path, label) => {
      callbacks.onOpenOverviewReport?.({
        leadName: task.leadName,
        reportPath: path,
        title: `${task.leadName} · ${[code, title].filter(Boolean).join(' · ')}`,
        label,
        returnToTaskId: task.id,
      });
    };

    if (task.latestSummary?.reportFile) {
      seenPaths.add(task.latestSummary.reportFile);
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'td-report-btn is-primary';
      b.textContent = '打开完整详报';
      b.addEventListener('click', () => openRep(task.latestSummary.reportFile, task.latestSummary.reportFile.split('/').pop()));
      actions.appendChild(b);
    }
    if (task.summaryFile && !seenPaths.has(task.summaryFile)) {
      seenPaths.add(task.summaryFile);
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'td-report-btn';
      b.textContent = '打开简报';
      b.addEventListener('click', () => openRep(task.summaryFile, task.summaryFile.split('/').pop()));
      actions.appendChild(b);
    }
    for (const rep of reports) {
      const p = rep.reportFile || (rep.file ? `reports/${rep.file}` : '');
      if (!p || seenPaths.has(p)) continue;
      seenPaths.add(p);
      const shortName = stripSummaryExt(rep.file) || p.split('/').pop();
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'td-report-btn num';
      b.textContent = shortName;
      b.addEventListener('click', () => openRep(p, p.split('/').pop()));
      actions.appendChild(b);
    }
    if (actions.childElementCount > 0) sec.appendChild(actions);
    wrap.appendChild(sec);
  }

  bodyEl.appendChild(wrap);
}

export function createOverviewController({
  $,
  store,
  quickLook,
  getRenderer,
  popovers,
  focusConversation,
  enterOverview,
  fetchDecisions,
}) {
  const { state } = store;
  let pendingRevealId = '';

  function getDrawerCallbacks() {
    return {
      onSelectOverviewTask: selectTask,
      onRevealOverviewTask: revealTask,
      onFocusConversation: (entry) => { popovers.closeAllPopovers(); focusConversation(entry); },
      onJumpToTaskDecision: (decKey, leadName) => {
        popovers.closeAllPopovers();
        quickLook.closePreview({ rerender: false });
        store.setViewMode('triage');
        if (state.scope === 'lead' && state.selectedLead && state.selectedLead !== leadName) {
          store.setScope('all', '');
        }
        state.activeKey = decKey;
        fetchDecisions({ silent: true });
        getRenderer().renderAll();
      },
      onOpenOverviewReport: (opts) => quickLook.openReport({ ...opts, drawerCallbacks: getDrawerCallbacks() }),
    };
  }

  function selectTask(taskId, { openDrawer = true } = {}) {
    if (!taskId) return;
    store.setOverviewFocusedTask(taskId);
    const { forest } = getRenderer().getOverviewContext();
    const task = forest?.byId?.get(taskId);
    if (openDrawer && task) {
      quickLook.openTaskDrawer({ task, forest, drawerCallbacks: getDrawerCallbacks() });
    } else {
      getRenderer().renderOverview();
    }
    const esc = typeof CSS !== 'undefined' && typeof CSS.escape === 'function' ? CSS.escape(taskId) : taskId;
    $('overview-scroll')?.querySelector?.(`[data-task-id="${esc}"]`)?.scrollIntoView?.({ block: 'nearest' });
  }

  function revealTask(taskId) {
    if (!taskId) return;
    const { forest } = getRenderer().getOverviewContext();
    if (forest?.byId?.has(taskId)) {
      store.expandOverviewAncestors(collectAncestorIds(taskId, forest.byId));
      selectTask(taskId, { openDrawer: true });
    } else {
      pendingRevealId = taskId;
    }
  }

  function consumePendingReveal() {
    if (!pendingRevealId) return;
    const target = pendingRevealId;
    const { forest } = getRenderer().getOverviewContext();
    if (forest?.byId?.has(target)) {
      pendingRevealId = '';
      store.expandOverviewAncestors(collectAncestorIds(target, forest.byId));
      selectTask(target, { openDrawer: true });
    }
  }

  function syncOpenDrawer() {
    if (!state.preview || state.preview.evidence?.kind !== 'task_drawer' || !state.preview.task?.id) return;
    const { forest } = getRenderer().getOverviewContext();
    const fresh = forest?.byId?.get(state.preview.task.id);
    if (fresh) {
      quickLook.openTaskDrawer({ task: fresh, forest, drawerCallbacks: getDrawerCallbacks() });
    }
  }

  function stepRow(delta) {
    const { visibleRows } = getRenderer().getOverviewContext();
    if (!visibleRows || visibleRows.length === 0) return;
    const curIdx = visibleRows.findIndex((r) => r.node.id === state.overviewFocusedTaskId);
    const nextIdx = curIdx === -1
      ? (delta > 0 ? 0 : visibleRows.length - 1)
      : Math.max(0, Math.min(visibleRows.length - 1, curIdx + delta));
    const nextId = visibleRows[nextIdx]?.node?.id;
    if (nextId) selectTask(nextId, { openDrawer: Boolean(state.preview?.evidence?.kind === 'task_drawer') });
  }

  function expandOrDescendRow() {
    const { visibleRows } = getRenderer().getOverviewContext();
    const idx = visibleRows.findIndex((r) => r.node.id === state.overviewFocusedTaskId);
    if (idx === -1) return;
    const row = visibleRows[idx];
    if (row.hasChildren && !row.expanded) {
      store.setOverviewNodeExpanded(row.node.id, true);
      getRenderer().renderOverview();
    } else if (row.hasChildren && row.expanded && visibleRows[idx + 1]) {
      selectTask(visibleRows[idx + 1].node.id, { openDrawer: Boolean(state.preview?.evidence?.kind === 'task_drawer') });
    }
  }

  function collapseOrAscendRow() {
    const { visibleRows } = getRenderer().getOverviewContext();
    const row = visibleRows.find((r) => r.node.id === state.overviewFocusedTaskId);
    if (!row) return;
    if (row.hasChildren && row.expanded) {
      store.setOverviewNodeExpanded(row.node.id, false);
      getRenderer().renderOverview();
    } else if (row.node.parentId) {
      selectTask(row.node.parentId, { openDrawer: Boolean(state.preview?.evidence?.kind === 'task_drawer') });
    }
  }

  function openFocusedDrawer({ toggle = false } = {}) {
    const { visibleRows } = getRenderer().getOverviewContext();
    const targetId = state.overviewFocusedTaskId || visibleRows[0]?.node?.id || '';
    if (!targetId) return;
    if (toggle && state.preview?.decisionKey === `overview-task::${targetId}`) {
      quickLook.closePreview();
      return;
    }
    selectTask(targetId, { openDrawer: true });
  }

  function jumpToTaskFromDecision(taskId) {
    pendingRevealId = String(taskId || '').trim();
    enterOverview({ switchToAll: state.scope !== 'all' });
    consumePendingReveal();
  }

  return {
    getDrawerCallbacks,
    selectTask,
    revealTask,
    consumePendingReveal,
    syncOpenDrawer,
    stepRow,
    expandOrDescendRow,
    collapseOrAscendRow,
    openFocusedDrawer,
    jumpToTaskFromDecision,
    callbacks: {
      onSetOverviewGroupBy: (mode) => { store.setOverviewGroupBy(mode); getRenderer().renderOverview(); },
      onSetOverviewInstanceFilter: (lead) => { store.setOverviewInstanceFilter(lead); getRenderer().renderOverview(); },
      onSetOverviewStatusFilter: (mode) => { store.setOverviewStatusFilter(mode); getRenderer().renderOverview(); },
      onToggleOverviewNode: (id, expand) => { store.setOverviewNodeExpanded(id, expand); getRenderer().renderOverview(); },
      onExpandAllOverview: (ids) => { store.expandAllOverviewNodes(ids); getRenderer().renderOverview(); },
      onCollapseAllOverview: (ids) => { store.collapseAllOverviewNodes(ids); getRenderer().renderOverview(); },
      onSelectOverviewTask: selectTask,
      onRevealOverviewTask: revealTask,
      onJumpToTaskInOverview: jumpToTaskFromDecision,
      onOpenOverviewReport: (opts) => quickLook.openReport({ ...opts, drawerCallbacks: getDrawerCallbacks() }),
    },
  };
}
