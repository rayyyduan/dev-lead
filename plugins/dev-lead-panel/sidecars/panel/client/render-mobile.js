/**
 * Mobile 4-Zone Minimal Decision Console (PWA) — DOM Renderer.
 * Re-exports pure model helpers from `./mobile-model.js`.
 * Strictly 4 zones (NO mobile chat/code editor input box).
 */

import { escHtml, formatWait, renderSafeMarkdown } from './format.js';
import {
  collectMobileFourZones,
  extractMobileBriefLines,
  findRecommendedOption,
  formatDeliveryStateMeta,
} from './mobile-model.js';

export {
  MOBILE_BREAKPOINT_PX,
  collectMobileFourZones,
  extractMobileBriefLines,
  findRecommendedOption,
  formatDeliveryStateMeta,
  formatVerificationBadge,
  makeIdempotentRequestId,
  resolveLayoutMode,
  submitWithIdempotentRetry,
} from './mobile-model.js';

const MOBILE_STATE_LABELS = Object.freeze({
  needs_you: '待拍板',
  working: '进行中',
  waiting: '等待中',
  planned: '待办',
  done: '已完成',
  canceled: '已取消',
});

function formatCompactMobileBreadcrumb(crumbs) {
  const list = Array.isArray(crumbs) ? crumbs.filter((c) => c && (c.title || c.code)) : [];
  if (list.length === 0) return '';
  const fmt = (c) => (c.code ? `${c.code} ${c.title || ''}`.trim() : String(c.title || c.id || ''));
  if (list.length <= 2) return list.map(fmt).join(' › ');
  return `${fmt(list[0])} › … › ${fmt(list[list.length - 1])}`;
}

export function createMobileRenderer({ $, store, callbacks }) {
  const { state } = store;

  function renderDecisionZone(container, zones, nowMs) {
    const section = document.createElement('section');
    section.id = 'mobile-zone-decisions';
    section.className = 'mobile-zone';
    section.setAttribute('aria-label', '待我决定');
    section.innerHTML = `
      <div class="mobile-zone-head">
        <span class="mobile-zone-title"><span class="mobile-zone-dot"></span>待我决定</span>
        <span class="mobile-zone-count num">${zones.decisionsWaiting.length}</span>
      </div>
    `;

    for (const receipt of zones.receipts) {
      const meta = formatDeliveryStateMeta(receipt.deliveryState);
      const remainSec = receipt.undoUntilMs > nowMs ? Math.ceil((receipt.undoUntilMs - nowMs) / 1000) : 0;
      const showUndo = Boolean(receipt.deliveryId && meta.canUndo && remainSec > 0);
      const card = document.createElement('article');
      card.className = `mobile-receipt-card${meta.state === 'failed' ? ' is-failed' : ''}`;
      card.dataset.receiptKey = receipt.key;
      card.innerHTML = `
        <div class="mobile-receipt-top">
          <span class="mobile-receipt-title">${escHtml(receipt.item?.title || receipt.key)}</span>
          <span class="mobile-delivery-badge tone-${escHtml(meta.tone)}">${escHtml(meta.label)}</span>
        </div>
        <div class="mobile-receipt-choice">
          ${escHtml(receipt.item?.leadName || '')} · 已选：<strong>${escHtml(receipt.selectedOption || '已提交')}</strong>
          ${receipt.retrying ? `<span>（弱网重试中 ${receipt.attempt || 1}/3…）</span>` : ''}
          ${receipt.error ? `<div class="mobile-exc-reason">${escHtml(receipt.error)}</div>` : ''}
        </div>
      `;
      if (showUndo || meta.state === 'failed') {
        const actions = document.createElement('div');
        actions.className = 'mobile-receipt-actions';
        if (showUndo) {
          const undoBtn = document.createElement('button');
          undoBtn.type = 'button';
          undoBtn.className = 'mobile-undo-btn';
          undoBtn.dataset.mobileUndo = receipt.deliveryId;
          undoBtn.textContent = `撤销 (${remainSec}s)`;
          undoBtn.addEventListener('click', () => callbacks.onMobileUndoDecision(receipt));
          actions.appendChild(undoBtn);
        }
        if (meta.state === 'failed') {
          const retryBtn = document.createElement('button');
          retryBtn.type = 'button';
          retryBtn.className = 'mobile-retry-btn';
          retryBtn.textContent = '同请求 ID 重试';
          retryBtn.addEventListener('click', () => callbacks.onMobileRetryReceipt(receipt));
          actions.appendChild(retryBtn);
        }
        card.appendChild(actions);
      }
      section.appendChild(card);
    }

    if (zones.decisionsWaiting.length === 0) {
      if (zones.receipts.length === 0) {
        const empty = document.createElement('div');
        empty.className = 'mobile-empty-card';
        empty.textContent = '当前没有待你拍板的事项';
        section.appendChild(empty);
      }
      container.appendChild(section);
      return;
    }

    for (const item of zones.decisionsWaiting) {
      const wait = formatWait(item.sinceMs, nowMs);
      const briefLines = extractMobileBriefLines(item, 3);
      const rec = findRecommendedOption(item);
      const options = Array.isArray(item.options) && item.options.length > 0
        ? item.options
        : [{ key: 'A', label: '同意按默认方案继续', detail: '', recommended: true }];

      const codePart = String(item.taskCode || item.taskId || '').trim();
      const titlePart = String(item.taskTitle || '').trim();
      const boundTaskLabel = item.taskId
        ? (titlePart && titlePart !== codePart ? `${codePart} · ${titlePart}` : codePart)
        : '';
      const crumbText = Array.isArray(item.breadcrumb) && item.breadcrumb.length >= 2
        ? formatCompactMobileBreadcrumb(item.breadcrumb)
        : '';
      const card = document.createElement('article');
      card.className = 'mobile-card';
      card.dataset.decisionKey = item.key;
      card.innerHTML = `
        <div class="mobile-card-meta">
          <span class="mobile-card-meta-left">
            <span class="mobile-lead-pill">${escHtml(item.leadName)}</span>
            <span class="mobile-code-mono">${escHtml(item.decisionId)}</span>
            ${!crumbText && boundTaskLabel ? `<span class="mobile-code-mono">${escHtml(boundTaskLabel)}</span>` : ''}
          </span>
          <span class="num">${escHtml(wait.label)}</span>
        </div>
        ${crumbText ? `<div class="mobile-breadcrumb">${escHtml(crumbText)}</div>` : ''}
        <h2 class="mobile-card-question">${escHtml(item.title)}</h2>
        ${briefLines.length > 0 ? `<p class="mobile-card-brief">${escHtml(briefLines.join(' · '))}</p>` : ''}
        ${rec ? `<div class="mobile-rec-callout"><span class="mobile-rec-head">推荐：${escHtml(rec.label || rec.key)}</span>${rec.detail ? `<span class="mobile-rec-reason">${escHtml(rec.detail)}</span>` : ''}</div>` : ''}
      `;

      const optList = document.createElement('div');
      optList.className = 'mobile-option-list';
      for (const opt of options) {
        const label = String(opt?.label || opt?.key || '').trim();
        if (!label) continue;
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = `mobile-opt-btn${opt.recommended ? ' is-recommended' : ''}`;
        btn.dataset.mobileOption = label;
        btn.innerHTML = `
          <span class="mobile-opt-main">
            <span class="mobile-opt-label">${escHtml(label)}</span>
            ${opt.detail ? `<span class="mobile-opt-detail">${escHtml(opt.detail)}</span>` : ''}
          </span>
          ${opt.recommended ? '<span class="mobile-opt-tag">推荐</span>' : ''}
        `;
        btn.addEventListener('click', () => callbacks.onMobileSubmitDecision(item, label));
        optList.appendChild(btn);
      }
      card.appendChild(optList);
      section.appendChild(card);
    }
    container.appendChild(section);
  }

  function renderExceptionZone(container, zones) {
    const section = document.createElement('section');
    section.id = 'mobile-zone-exceptions';
    section.className = 'mobile-zone';
    section.setAttribute('aria-label', '出现异常');
    section.innerHTML = `
      <div class="mobile-zone-head">
        <span class="mobile-zone-title"><span class="mobile-zone-dot is-danger"></span>出现异常</span>
        <span class="mobile-zone-count num">${zones.exceptions.length}</span>
      </div>
    `;
    if (zones.exceptions.length === 0) {
      section.innerHTML += '<div class="mobile-empty-card">暂无失败、超期或失联任务</div>';
    } else {
      for (const task of zones.exceptions) {
        const shortTitle = String(task.shortTitle || '').trim();
        const fullTitle = String(task.title || '').trim();
        const primaryTitle = shortTitle || fullTitle;
        const crumbText = formatCompactMobileBreadcrumb(task.breadcrumb);
        const card = document.createElement('article');
        card.className = 'mobile-card is-danger';
        card.innerHTML = `
          <div class="mobile-card-meta">
            <span class="mobile-card-meta-left">
              <span class="mobile-lead-pill">${escHtml(task.leadName)}</span>
              <span class="mobile-code-mono">${escHtml(task.code || task.taskId || task.id)}</span>
            </span>
            <span class="mobile-status-pill is-danger">${escHtml(task.exceptionKind)}</span>
          </div>
          ${crumbText ? `<div class="mobile-breadcrumb">${escHtml(crumbText)}</div>` : ''}
          <div class="mobile-card-question">${escHtml(primaryTitle)}</div>
          ${shortTitle && fullTitle && fullTitle !== shortTitle ? `<div class="mobile-task-full">${escHtml(fullTitle)}</div>` : ''}
          <div class="mobile-exc-reason">${escHtml(task.exceptionReason)}</div>
        `;
        section.appendChild(card);
      }
    }
    container.appendChild(section);
  }

  function renderReviewZone(container, zones) {
    const section = document.createElement('section');
    section.id = 'mobile-zone-review';
    section.className = 'mobile-zone';
    section.setAttribute('aria-label', '待我验收');
    section.innerHTML = `
      <div class="mobile-zone-head">
        <span class="mobile-zone-title"><span class="mobile-zone-dot is-ready"></span>待我验收</span>
        <span class="mobile-zone-count num">${zones.awaitingReview.length}</span>
      </div>
    `;
    if (zones.awaitingReview.length === 0) {
      section.innerHTML += '<div class="mobile-empty-card">暂无等待验收的任务</div>';
      container.appendChild(section);
      return;
    }
    for (const task of zones.awaitingReview) {
      const shortTitle = String(task.shortTitle || '').trim();
      const fullTitle = String(task.title || '').trim();
      const primaryTitle = shortTitle || fullTitle;
      const card = document.createElement('article');
      card.className = 'mobile-card is-ready';
      const badge = task.verificationBadge;
      card.innerHTML = `
        <div class="mobile-card-meta">
          <span class="mobile-card-meta-left">
            <span class="mobile-lead-pill">${escHtml(task.leadName)}</span>
            <span class="mobile-code-mono">${escHtml(task.code || task.taskId || task.id)}</span>
          </span>
          <span class="mobile-status-pill ${escHtml(badge.cls)}">${escHtml(badge.label)}</span>
        </div>
        <div class="mobile-card-question">${escHtml(primaryTitle)}</div>
        ${shortTitle && fullTitle && fullTitle !== shortTitle ? `<div class="mobile-task-full">${escHtml(fullTitle)}</div>` : ''}
      `;
      if (task.previewSummaryFile || task.previewReportFile) {
        const previewBtn = document.createElement('button');
        previewBtn.type = 'button';
        previewBtn.className = 'mobile-preview-btn';
        previewBtn.textContent = '查看详报预览';
        previewBtn.addEventListener('click', () => {
          callbacks.onMobileOpenReport({
            leadName: task.leadName,
            title: shortTitle ? `${task.code ? `${task.code} · ` : ''}${shortTitle}` : fullTitle,
            summaryFile: task.previewSummaryFile,
            reportFile: task.previewReportFile,
          });
        });
        card.appendChild(previewBtn);
      }
      section.appendChild(card);
    }
    container.appendChild(section);
  }

  function renderAllTasksZone(container, zones) {
    const section = document.createElement('section');
    section.id = 'mobile-zone-all-tasks';
    section.className = 'mobile-zone';
    section.setAttribute('aria-label', '折叠全部任务');

    const details = document.createElement('details');
    details.className = 'mobile-all-tasks-details';
    if (state.mobileAllTasksExpanded) details.open = true;
    details.addEventListener('toggle', () => { state.mobileAllTasksExpanded = details.open; });

    const summary = document.createElement('summary');
    summary.className = 'mobile-all-tasks-summary';
    summary.innerHTML = `
      <span class="mobile-zone-title"><span class="mobile-zone-dot is-muted"></span>全部在途任务</span>
      <span class="mobile-zone-count num">${zones.totalActiveTasks}</span>
    `;
    details.appendChild(summary);

    const body = document.createElement('div');
    body.className = 'mobile-all-tasks-body';
    if (zones.totalActiveTasks === 0) {
      body.innerHTML = '<div class="mobile-empty-card">当前没有在途任务</div>';
    } else {
      for (const group of zones.allTasksByInstance) {
        if (group.tasks.length === 0) continue;
        const gEl = document.createElement('div');
        gEl.className = 'mobile-inst-group';
        gEl.innerHTML = `<div class="mobile-inst-group-head"><span>${escHtml(group.leadName)}</span><span class="num">${group.count}</span></div>`;
        for (const t of group.tasks) {
          const hasKids = Number(t.childStats?.total || 0) > 0 || (zones.childrenById?.get(t.id)?.length || 0) > 0;
          const row = document.createElement(hasKids ? 'button' : 'div');
          if (hasKids) row.type = 'button';
          row.className = `mobile-mini-task-row${hasKids ? ' mobile-mini-task-btn' : ''}`;
          const label = String(t.shortTitle || '').trim() || String(t.title || '').trim();
          const stKey = String(t.state || '').toLowerCase();
          const stText = t.stateLabel || MOBILE_STATE_LABELS[stKey] || t.displayStatusLabel || '进行中';
          const cs = t.childStats;
          const effTot = cs ? Math.max(0, Number(cs.total || 0) - Number(cs.canceled || 0)) : 0;
          const progHtml = cs && Number(cs.total || 0) > 0
            ? `<span class="ov-progress-pill num">${escHtml(`${Number(cs.done || 0)}/${effTot || cs.total}`)}</span>` : '';
          const alertCnt = Number(t.subtreeAlerts?.needsYou || 0);
          const alertHtml = alertCnt > 0 ? `<span class="mobile-status-pill is-warn">⚡${alertCnt}</span>` : '';
          row.innerHTML = `
            <span class="mobile-mini-task-title" title="${escHtml(t.title || label)}">${escHtml(t.code ? `${t.code} · ${label}` : label)}</span>
            <span class="mobile-mini-meta">${progHtml}${alertHtml}<span class="mobile-status-pill is-muted">${escHtml(stText)}</span></span>
          `;
          if (hasKids) {
            row.addEventListener('click', () => callbacks.onMobileOpenSubtree?.(t.id));
          }
          gEl.appendChild(row);
        }
        body.appendChild(gEl);
      }
    }
    details.appendChild(body);
    section.appendChild(details);
    container.appendChild(section);
  }

  function renderReportSheet(root) {
    const preview = state.mobileReportPreview;
    if (!preview) return;
    const sheet = document.createElement('div');
    sheet.id = 'mobile-report-sheet';
    sheet.className = 'mobile-report-sheet';
    sheet.setAttribute('role', 'dialog');
    sheet.setAttribute('aria-label', '详报预览');

    const head = document.createElement('div');
    head.className = 'mobile-report-head';
    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'mobile-switch-btn';
    closeBtn.textContent = '返回';
    closeBtn.addEventListener('click', () => callbacks.onMobileCloseReport());
    const titleEl = document.createElement('span');
    titleEl.className = 'mobile-report-title';
    titleEl.textContent = preview.title || '详报预览';
    head.append(closeBtn, titleEl);

    const body = document.createElement('div');
    body.className = 'mobile-report-body markdown-body';
    if (preview.loading) body.textContent = '正在加载详报…';
    else if (preview.error) body.innerHTML = `<div class="mobile-exc-reason">${escHtml(preview.error)}</div>`;
    else body.innerHTML = renderSafeMarkdown(preview.content || '（暂无详报正文）');

    sheet.append(head, body);
    root.appendChild(sheet);
  }

  function renderSubtreeSheet(root, zones) {
    const rootId = String(state.mobileSubtreeRootId || '').trim();
    if (!rootId) return;
    const rootTask = zones.tasksById?.get(rootId);
    if (!rootTask) return;
    const sheet = document.createElement('div');
    sheet.id = 'mobile-subtree-sheet';
    sheet.className = 'mobile-report-sheet';
    sheet.setAttribute('role', 'dialog');
    sheet.setAttribute('aria-label', '子树明细');

    const head = document.createElement('div');
    head.className = 'mobile-report-head';
    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'mobile-switch-btn';
    closeBtn.textContent = '返回';
    closeBtn.addEventListener('click', () => callbacks.onMobileCloseSubtree?.());
    const titleEl = document.createElement('span');
    titleEl.className = 'mobile-report-title';
    titleEl.textContent = rootTask.code ? `${rootTask.code} · ${rootTask.title}` : rootTask.title;
    head.append(closeBtn, titleEl);

    const body = document.createElement('div');
    body.className = 'mobile-report-body';
    const list = document.createElement('div');
    list.className = 'mobile-subtree-list';

    const visited = new Set();
    const appendBranch = (node, depth) => {
      if (!node?.id || visited.has(node.id)) return;
      visited.add(node.id);
      const item = document.createElement('div');
      item.className = 'mobile-subtree-item';
      if (depth > 0) item.style.marginLeft = `${Math.min(depth, 2) * 14}px`;
      const stKey = String(node.state || '').toLowerCase();
      const stText = node.stateLabel || MOBILE_STATE_LABELS[stKey] || '进行中';
      const toneCls = stKey === 'needs_you' ? 'is-warn' : (stKey === 'done' ? 'is-ready' : 'is-muted');
      const codePrefix = node.taskId && node.taskId !== node.title ? `${node.taskId} · ` : '';
      item.innerHTML =
        `<span class="mobile-mini-task-title">${escHtml(codePrefix + (node.title || node.id))}</span>` +
        `<span class="mobile-status-pill ${toneCls}">${escHtml(stText)}</span>`;
      list.appendChild(item);
      for (const ch of zones.childrenById?.get(node.id) || []) appendBranch(ch, depth + 1);
    };
    appendBranch(rootTask, 0);
    body.appendChild(list);
    sheet.append(head, body);
    root.appendChild(sheet);
  }

  function renderMobileView() {
    const root = $('mobile-view');
    if (!root) return;
    const nowMs = Date.now();
    const zones = collectMobileFourZones({
      decisions: state.rawDecisions,
      overviewData: state.overviewData,
      receipts: [...state.mobileReceipts.values()],
      inFlightItems: state.serverInFlight,
      nowMs,
    });

    root.textContent = '';
    const inner = document.createElement('div');
    inner.className = 'mobile-view-inner';

    const modeBar = document.createElement('div');
    modeBar.className = 'mobile-mode-bar';
    modeBar.innerHTML = '<div class="mobile-mode-title"><span>决策台</span></div>';
    const toDesktopBtn = document.createElement('button');
    toDesktopBtn.type = 'button';
    toDesktopBtn.id = 'btn-switch-desktop';
    toDesktopBtn.className = 'mobile-switch-btn';
    toDesktopBtn.textContent = '桌面版';
    toDesktopBtn.addEventListener('click', () => callbacks.onSwitchLayoutMode('desktop'));
    modeBar.appendChild(toDesktopBtn);
    inner.appendChild(modeBar);

    renderDecisionZone(inner, zones, nowMs);
    renderExceptionZone(inner, zones);
    renderReviewZone(inner, zones);
    renderAllTasksZone(inner, zones);

    root.appendChild(inner);
    renderSubtreeSheet(root, zones);
    renderReportSheet(root);
  }

  return { renderMobileView };
}
