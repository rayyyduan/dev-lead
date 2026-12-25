/**
 * Frontend View Shared Helpers — Micro-icons, badges, and textarea auto-grow.
 */

import { escHtml, formatHarnessBadge } from './format.js';

export function evidenceIconSvg(kind) {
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

export function evidenceKindLabel(kind) {
  switch (kind) {
    case 'image': return '图片';
    case 'video': return '录屏';
    case 'link': return '外链';
    default: return '详报';
  }
}

export function renderHarnessBadgeHtml(harness, { compact = false } = {}) {
  const badge = formatHarnessBadge(harness);
  if (!badge) return '';
  return `<span class="harness-badge harness-${escHtml(badge.id)}${compact ? ' is-compact' : ''}">${escHtml(badge.label)}</span>`;
}

export function renderRoleBadgeHtml(role, { compact = false } = {}) {
  if (role !== 'meta') return '';
  return `<span class="role-badge role-meta${compact ? ' is-compact' : ''}">总管</span>`;
}

export function renderEvidenceMicroIconsHtml(evidences) {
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
