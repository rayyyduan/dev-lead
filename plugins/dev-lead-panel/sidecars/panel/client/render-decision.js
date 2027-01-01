/**
 * Frontend View Renderer — Decision Letter, Evidence Cards, Unified Composer & Inbox Zero Empty State.
 */

import { escHtml, formatWait } from './format.js';
import {
  bindPluginSlotInteractions,
  getDecisionMetaCards,
  renderDecisionMetaRowsHtml,
} from './render-plugin-slots.js';
import {
  autoGrowTextarea,
  evidenceIconSvg,
  evidenceKindLabel,
  renderHarnessBadgeHtml,
} from './render-shared.js';

export function createDecisionRenderer({ $, store, api, isInHost, callbacks }) {
  const { state } = store;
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
      bodyResizeObserver = new ResizeObserver(() => scheduleExpandButtonSync());
      bodyResizeObserver.observe(bodyEl);
    } else if (typeof window !== 'undefined') {
      bodyResizeObserver = { fallback: true };
      window.addEventListener('resize', scheduleExpandButtonSync);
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
          ? state.selectedLead ? `${state.selectedLead} 已清零` : '当前筛选实例已清零'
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
        callbacks.onOpenOverview({ switchToAll: state.totalInProgress === 0 && state.totalInProgressAll > 0 });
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
    $('btn-send').disabled = !Boolean(draft && (draft.selectedOption || draft.note.trim()));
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
    if (input.value !== draft.note) input.value = draft.note;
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

    const crumbs = Array.isArray(item.breadcrumb) ? item.breadcrumb.filter((c) => c && (c.title || c.code || c.id)) : [];
    const crumbEl = $('decision-breadcrumb');
    if (crumbEl) {
      crumbEl.textContent = '';
      if (crumbs.length >= 2) {
        crumbs.forEach((c, idx) => {
          if (idx > 0) {
            const sep = document.createElement('span');
            sep.className = 'dec-crumb-sep';
            sep.textContent = '›';
            sep.setAttribute('aria-hidden', 'true');
            crumbEl.appendChild(sep);
          }
          const isLeaf = idx === crumbs.length - 1;
          const codePart = String(c.code || c.taskId || '').trim();
          const titlePart = String(c.title || '').trim();
          const text = codePart && titlePart && titlePart !== codePart ? `${codePart} ${titlePart}` : (titlePart || codePart || c.id);
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.className = `dec-crumb-btn${isLeaf ? ' is-leaf' : ''}`;
          btn.textContent = text;
          btn.title = `在「在途」视图中定位：${text}`;
          btn.addEventListener('click', () => callbacks.onJumpToTaskInOverview?.(c.id, item.leadName));
          crumbEl.appendChild(btn);
        });
        crumbEl.classList.remove('hidden');
      } else {
        crumbEl.classList.add('hidden');
      }
    }

    const taskSlot = $('meta-task-slot');
    if (taskSlot) {
      const boundTaskId = String(item.taskId || '').trim();
      const boundTaskCode = String(item.taskCode || '').trim();
      const boundTaskTitle = String(item.taskTitle || '').trim();
      if (boundTaskId && crumbs.length < 2) {
        const codePart = boundTaskCode || boundTaskId;
        const label = boundTaskTitle && boundTaskTitle !== codePart ? `${codePart} · ${boundTaskTitle}` : codePart;
        taskSlot.textContent = label;
        taskSlot.title = `关联任务：${label}`;
        taskSlot.classList.remove('hidden');
      } else {
        taskSlot.textContent = '';
        taskSlot.title = '';
        taskSlot.classList.add('hidden');
      }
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

    const pluginMetaEl = $('decision-plugin-meta');
    if (pluginMetaEl) {
      const metaHtml = renderDecisionMetaRowsHtml(getDecisionMetaCards(state.pluginSlots, item.key));
      pluginMetaEl.innerHTML = metaHtml;
      pluginMetaEl.classList.toggle('hidden', !metaHtml);
      if (metaHtml) {
        bindPluginSlotInteractions(pluginMetaEl, {
          isInHost,
          onRunPluginAction: callbacks.onRunPluginAction,
          onOpenExternalUrl: callbacks.onOpenExternalUrl,
        });
      }
    }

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

  return {
    renderEmptyState,
    renderWaitTime,
    updateSendButton,
    renderComposer,
    renderDecisionLetter,
  };
}
