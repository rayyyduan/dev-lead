/**
 * Secondary Collapsible Overview Sections — Orphan summaries & recent audit events.
 */

import { escHtml, formatAuditEvent, formatRelativeTime, stripMarkdownInline } from './format.js';

const CHEV_SVG =
  '<svg class="ov-summary-chev" viewBox="0 0 12 12" aria-hidden="true">' +
  '<path d="M4.5 3L7.5 6L4.5 9" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"/>' +
  '</svg>';

const cleanPlainSummary = (preview) =>
  String(preview || '').split(/\r?\n/).map((line) => stripMarkdownInline(line)).filter(Boolean).join('\n');
const stripSummaryExt = (name) =>
  String(name || '').endsWith('.summary.md') ? name.slice(0, -'.summary.md'.length) : String(name || '');

export function renderOverviewSecondarySections(instances, { state, nowMs, callbacks, isReportPreviewActive }) {
  const mkEl = (tag, className, text = '') => {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text) el.textContent = text;
    return el;
  };
  const nodes = [];
  for (const inst of instances) {
    if (state.overviewInstanceFilter && inst.name !== state.overviewInstanceFilter) continue;
    const orphans = Array.isArray(inst.orphanSummaries) ? inst.orphanSummaries : [];
    if (orphans.length > 0) {
      const sec = mkEl('div', 'ov-section ov-orphans-section');
      const isOpen = state.expandedOrphans.has(inst.name);
      const toggleBtn = mkEl('button', 'ov-events-toggle ov-orphans-toggle');
      toggleBtn.type = 'button';
      toggleBtn.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
      toggleBtn.innerHTML = `${CHEV_SVG}<span>${escHtml(inst.name)} · 其他未归属报告</span><span class="ov-events-count num">(${orphans.length})</span>`;
      toggleBtn.addEventListener('click', () => callbacks.onToggleOrphans?.(inst.name));
      sec.appendChild(toggleBtn);
      if (isOpen) {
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
            repBtn.addEventListener('click', () => callbacks.onOpenOverviewReport?.({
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
      }
      nodes.push(sec);
    }

    const recentEvents = Array.isArray(inst.recentEvents) ? inst.recentEvents.slice(0, 5) : [];
    if (recentEvents.length > 0) {
      const evSec = mkEl('div', 'ov-section ov-events-section');
      const isEventsOpen = state.expandedEvents.has(inst.name);
      const toggleBtn = mkEl('button', 'ov-events-toggle');
      toggleBtn.type = 'button';
      toggleBtn.setAttribute('aria-expanded', isEventsOpen ? 'true' : 'false');
      toggleBtn.innerHTML = `${CHEV_SVG}<span>${escHtml(inst.name)} · 最近流转记录</span><span class="ov-events-count num">${recentEvents.length}</span>`;
      toggleBtn.addEventListener('click', () => callbacks.onToggleEvents?.(inst.name));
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
      nodes.push(evSec);
    }
  }
  return nodes;
}
