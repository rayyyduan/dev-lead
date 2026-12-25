/**
 * Frontend View Renderer — Wide Queue Rail, Narrow Queue Strip & Queue Popover.
 */

import { escHtml, formatClock, formatWait } from './format.js';
import { renderEvidenceMicroIconsHtml, renderHarnessBadgeHtml } from './render-shared.js';

export function createQueueRenderer({ $, store, callbacks }) {
  const { state } = store;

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

  return { renderQueueRail, renderQueueStrip, renderQueuePopover };
}
