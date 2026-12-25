/**
 * Frontend Controlled SDUI Renderer — 4 Semantic Plugin Slots (`topbar_badge`,
 * `overview_card`, `decision_meta_row`, `drawer_tab`).
 *
 * Security & Compatibility:
 *   - Zero arbitrary JS/CSS execution; all text passes through `escHtml`.
 *   - `markdown_card` reuses `renderSafeMarkdown`; URLs require `http://` or `https://`.
 *   - Unknown future `kind` values gracefully render escaped `title + fallbackText`
 *     with a soft version notice — never throws or blanks.
 */

import { escHtml, renderSafeMarkdown } from './markdown.js';

export const SUPPORTED_PLUGIN_CARD_KINDS = Object.freeze(
  new Set(['badge', 'stat_row', 'alert_list', 'key_value', 'markdown_card', 'link']),
);

export const UNKNOWN_KIND_FALLBACK_NOTE = '当前面板版本暂不支持该卡片样式，已按纯文本展示';

const ACTION_LABELS = Object.freeze({
  refresh_now: '立即刷新',
  run_now: '立即巡检',
  sync_now: '立即同步',
  retry: '重试',
});

export function sanitizePluginUrl(rawUrl) {
  const text = typeof rawUrl === 'string' ? rawUrl.trim() : '';
  if (!text) return null;
  try {
    const parsed = new URL(text);
    return parsed.protocol === 'http:' || parsed.protocol === 'https:' ? parsed.href : null;
  } catch {
    return null;
  }
}

export function normalizeSeverity(raw) {
  const key = String(raw || 'info').trim().toLowerCase();
  if (key === 'danger' || key === 'error' || key === 'high') return 'danger';
  if (key === 'warn' || key === 'warning' || key === 'amber') return 'warn';
  if (key === 'ready' || key === 'ok' || key === 'success') return 'ready';
  if (key === 'muted' || key === 'neutral') return 'muted';
  return 'info';
}

export function formatPluginActionLabel(actionId) {
  const key = String(actionId || '').trim();
  return ACTION_LABELS[key] || key || '执行';
}

export function normalizePluginSlots(rawSlots) {
  const src = rawSlots && typeof rawSlots === 'object' ? rawSlots : {};
  const decisionMetaByKey = {};
  if (src.decisionMetaByKey && typeof src.decisionMetaByKey === 'object' && !Array.isArray(src.decisionMetaByKey)) {
    for (const [k, list] of Object.entries(src.decisionMetaByKey)) {
      if (Array.isArray(list) && list.length > 0) decisionMetaByKey[k] = list;
    }
  }
  return {
    topbarBadges: Array.isArray(src.topbarBadges) ? src.topbarBadges : [],
    overviewCards: Array.isArray(src.overviewCards) ? src.overviewCards : [],
    decisionMetaByKey,
    drawerTabs: Array.isArray(src.drawerTabs) ? src.drawerTabs : [],
  };
}

export function getDecisionMetaCards(pluginSlots, decisionKey) {
  const slots = normalizePluginSlots(pluginSlots);
  const key = String(decisionKey || '').trim();
  const specific = key && Array.isArray(slots.decisionMetaByKey[key]) ? slots.decisionMetaByKey[key] : [];
  const wildcard = Array.isArray(slots.decisionMetaByKey['*']) ? slots.decisionMetaByKey['*'] : [];
  return [...specific, ...wildcard];
}

function renderSafeAnchor(rawUrl, label, cls = 'ps-link') {
  const safeHref = sanitizePluginUrl(rawUrl);
  const safeLabel = escHtml(label || rawUrl || '');
  if (!safeHref) return `<span class="${cls} is-plain">${safeLabel}</span>`;
  return (
    `<a class="${cls}" href="${escHtml(safeHref)}" data-plugin-external-url="${escHtml(safeHref)}" ` +
    `target="_blank" rel="noopener noreferrer">${safeLabel}</a>`
  );
}

function renderCardActionsHtml(card, busyKey) {
  const actions = Array.isArray(card?.allowedActions) ? card.allowedActions.filter((a) => typeof a === 'string' && a.trim()) : [];
  if (actions.length === 0 || !card?.pluginId) return '';
  const buttons = actions.map((actionId) => {
    const isBusy = busyKey === `${card.pluginId}::${actionId}`;
    const label = isBusy ? '执行中…' : formatPluginActionLabel(actionId);
    return (
      `<button type="button" class="ps-action-btn${isBusy ? ' is-busy' : ''}" ` +
      `data-plugin-id="${escHtml(card.pluginId)}" data-plugin-action="${escHtml(actionId)}" ` +
      `data-plugin-card-id="${escHtml(card.cardId || '')}"${isBusy ? ' disabled' : ''}>${escHtml(label)}</button>`
    );
  });
  return `<div class="ps-card-actions">${buttons.join('')}</div>`;
}

function extractKvEntries(payload) {
  const rawList = Array.isArray(payload.entries)
    ? payload.entries
    : Array.isArray(payload.pairs)
      ? payload.pairs
      : Array.isArray(payload.items)
        ? payload.items
        : null;
  if (rawList) {
    return rawList
      .filter((e) => e && typeof e === 'object')
      .map((e) => ({ key: String(e.key ?? e.label ?? ''), value: String(e.value ?? ''), url: e.url || '' }));
  }
  if (payload.fields && typeof payload.fields === 'object' && !Array.isArray(payload.fields)) {
    return Object.entries(payload.fields).map(([k, v]) => ({ key: String(k), value: String(v ?? ''), url: '' }));
  }
  return [];
}

function renderCardBody(kind, card, payload) {
  if (kind === 'badge') {
    const text = String(payload.label || card.fallbackText || card.title || '').trim();
    const detail = String(payload.detail || '').trim();
    return (
      `<div class="ps-badge-body">` +
      `<span class="ps-pill is-${normalizeSeverity(card.severity)}"><span class="ps-dot" aria-hidden="true"></span><span>${escHtml(text)}</span></span>` +
      (detail ? `<span class="ps-badge-detail">${escHtml(detail)}</span>` : '') +
      `</div>`
    );
  }
  if (kind === 'stat_row') {
    const stats = Array.isArray(payload.stats) ? payload.stats : Array.isArray(payload.items) ? payload.items : [];
    if (stats.length === 0) return `<div class="ps-plain-text">${escHtml(card.fallbackText || card.title || '')}</div>`;
    return `<div class="ps-stat-row">${stats.slice(0, 8).map((st) => {
      const tone = st?.tone || st?.severity ? ` is-${normalizeSeverity(st.tone || st.severity)}` : '';
      const meta = st?.meta ? `<span class="ps-stat-meta">${escHtml(st.meta)}</span>` : '';
      return `<div class="ps-stat-cell${tone}"><span class="ps-stat-label">${escHtml(st?.label ?? st?.key ?? '')}</span><span class="ps-stat-value num">${escHtml(st?.value ?? '—')}</span>${meta}</div>`;
    }).join('')}</div>`;
  }
  if (kind === 'alert_list') {
    const items = Array.isArray(payload.items) ? payload.items : [];
    if (items.length === 0) return `<div class="ps-plain-text">${escHtml(card.fallbackText || '当前无告警项')}</div>`;
    return `<ul class="ps-alert-list">${items.slice(0, 10).map((item) => {
      const sev = normalizeSeverity(item?.severity || card.severity);
      const label = String(item?.label || item?.title || item?.text || '').trim();
      const labelHtml = item?.url ? renderSafeAnchor(item.url, label || item.url, 'ps-alert-link') : `<span class="ps-alert-label">${escHtml(label)}</span>`;
      const metaHtml = item?.meta ? `<span class="ps-alert-meta num">${escHtml(item.meta)}</span>` : '';
      return `<li class="ps-alert-item is-${sev}"><span class="ps-dot" aria-hidden="true"></span>${labelHtml}${metaHtml}</li>`;
    }).join('')}</ul>`;
  }
  if (kind === 'key_value') {
    const entries = extractKvEntries(payload);
    if (entries.length === 0) return `<div class="ps-plain-text">${escHtml(card.fallbackText || card.title || '')}</div>`;
    return `<div class="ps-kv-list">${entries.slice(0, 12).map((e) => {
      const valHtml = e.url ? renderSafeAnchor(e.url, e.value || e.url, 'ps-kv-link') : `<span class="ps-kv-val">${escHtml(e.value)}</span>`;
      return `<div class="ps-kv-row"><span class="ps-kv-key">${escHtml(e.key)}</span>${valHtml}</div>`;
    }).join('')}</div>`;
  }
  if (kind === 'markdown_card') {
    const md = String(payload.markdown || payload.content || card.fallbackText || '').trim();
    return `<div class="ps-md-body md-preview">${renderSafeMarkdown(md)}</div>`;
  }
  if (kind === 'link') {
    const label = String(payload.label || card.title || payload.url || '').trim();
    const desc = String(payload.description || card.fallbackText || '').trim();
    const safeHref = sanitizePluginUrl(payload.url);
    const linkHtml = safeHref
      ? renderSafeAnchor(safeHref, `${label} ↗`, 'ps-card-link')
      : `<span class="ps-card-link is-blocked">${escHtml(label)}</span>`;
    return `<div class="ps-link-body">${linkHtml}${desc && desc !== label ? `<div class="ps-link-desc">${escHtml(desc)}</div>` : ''}</div>`;
  }
  const text = String(card?.fallbackText || card?.title || '').trim();
  return (
    `<div class="ps-fallback-body" data-fallback-kind="${escHtml(kind || 'unknown')}">` +
    `<div class="ps-fallback-text">${escHtml(text)}</div>` +
    `<div class="ps-fallback-note">${escHtml(UNKNOWN_KIND_FALLBACK_NOTE)}</div>` +
    `</div>`
  );
}

export function renderPluginCardHtml(card, { busyKey = '', compact = false } = {}) {
  if (!card || typeof card !== 'object') return '';
  const kind = String(card.kind || '').trim().toLowerCase();
  const sev = normalizeSeverity(card.severity);
  const payload = card.payload && typeof card.payload === 'object' ? card.payload : {};
  const title = String(card.title || card.pluginName || card.pluginId || '').trim();
  const bodyHtml = renderCardBody(kind, card, payload);
  const actionsHtml = renderCardActionsHtml(card, busyKey);
  const extraCls = `${SUPPORTED_PLUGIN_CARD_KINDS.has(kind) ? '' : ' is-fallback'}${compact ? ' is-compact' : ''}`;
  return (
    `<article class="ps-card is-${sev}${extraCls}" ` +
    `data-plugin-id="${escHtml(card.pluginId || '')}" data-card-id="${escHtml(card.cardId || '')}" data-card-kind="${escHtml(kind || 'unknown')}">` +
    `<div class="ps-card-head"><div class="ps-card-title-wrap"><span class="ps-dot" aria-hidden="true"></span><span class="ps-card-title">${escHtml(title)}</span></div>${actionsHtml}</div>` +
    `<div class="ps-card-content">${bodyHtml}</div></article>`
  );
}

export function renderTopbarBadgesHtml(badges) {
  if (!Array.isArray(badges) || badges.length === 0) return '';
  return badges.slice(0, 4).map((card) => {
    const sev = normalizeSeverity(card?.severity);
    const payload = card?.payload && typeof card.payload === 'object' ? card.payload : {};
    const label = String(payload.label || card?.title || '').trim();
    if (!label) return '';
    const tip = String(card?.fallbackText || payload.detail || label).trim();
    return `<span class="ps-topbar-pill is-${sev}" title="${escHtml(tip)}" data-plugin-id="${escHtml(card?.pluginId || '')}" data-card-id="${escHtml(card?.cardId || '')}"><span class="ps-dot" aria-hidden="true"></span><span>${escHtml(label)}</span></span>`;
  }).filter(Boolean).join('');
}

export function renderDecisionMetaRowsHtml(cards) {
  if (!Array.isArray(cards) || cards.length === 0) return '';
  return cards.map((card) => {
    const kind = String(card?.kind || '').trim().toLowerCase();
    const sev = normalizeSeverity(card?.severity);
    const payload = card?.payload && typeof card.payload === 'object' ? card.payload : {};
    const title = String(card?.title || '').trim();

    if (!SUPPORTED_PLUGIN_CARD_KINDS.has(kind)) {
      return (
        `<div class="ps-decision-row is-${sev} is-fallback" data-fallback-kind="${escHtml(kind || 'unknown')}">` +
        `<span class="ps-dot" aria-hidden="true"></span><span class="ps-decision-title">${escHtml(title)}</span>` +
        `<span class="ps-decision-text">${escHtml(String(card?.fallbackText || title).trim())}</span>` +
        `<span class="ps-decision-note">${escHtml(UNKNOWN_KIND_FALLBACK_NOTE)}</span></div>`
      );
    }
    if (kind === 'link') {
      const linkHtml = renderSafeAnchor(payload.url, payload.label || title || payload.url, 'ps-decision-link');
      const detail = String(payload.description || card?.fallbackText || '').trim();
      return `<div class="ps-decision-row is-${sev}"><span class="ps-dot" aria-hidden="true"></span><span class="ps-decision-title">${escHtml(title)}</span>${linkHtml}${detail && detail !== title ? `<span class="ps-decision-text">${escHtml(detail)}</span>` : ''}</div>`;
    }
    if (kind === 'key_value') {
      const chips = extractKvEntries(payload).slice(0, 5).map((e) => {
        const val = e.url ? renderSafeAnchor(e.url, e.value || e.url, 'ps-decision-link') : escHtml(e.value);
        return `<span class="ps-decision-chip"><span class="ps-decision-k">${escHtml(e.key)}</span> ${val}</span>`;
      });
      const fallback = chips.length === 0 ? `<span class="ps-decision-text">${escHtml(card?.fallbackText || '')}</span>` : '';
      return `<div class="ps-decision-row is-${sev}"><span class="ps-dot" aria-hidden="true"></span><span class="ps-decision-title">${escHtml(title)}</span>${chips.join('')}${fallback}</div>`;
    }
    const summary = String(payload.label || card?.fallbackText || title).trim();
    const safeLink = payload.url ? renderSafeAnchor(payload.url, '查看 ↗', 'ps-decision-link') : '';
    return `<div class="ps-decision-row is-${sev}"><span class="ps-dot" aria-hidden="true"></span>${title && title !== summary ? `<span class="ps-decision-title">${escHtml(title)}</span>` : ''}<span class="ps-decision-text">${escHtml(summary)}</span>${safeLink}</div>`;
  }).join('');
}

export function renderOverviewPluginCardsHtml(cards, { busyKey = '' } = {}) {
  if (!Array.isArray(cards) || cards.length === 0) return '';
  const itemsHtml = cards.map((card) => renderPluginCardHtml(card, { busyKey })).join('');
  return (
    `<section class="ps-overview-section" aria-label="扩展插件卡片">` +
    `<div class="ps-overview-head"><span class="ps-overview-heading">插件扩展</span><span class="ps-overview-count num">${cards.length}</span></div>` +
    `<div class="ps-overview-grid">${itemsHtml}</div></section>`
  );
}

export function renderDrawerTabsHtml(tabs, { activeIndex = 0, expanded = false, busyKey = '' } = {}) {
  if (!Array.isArray(tabs) || tabs.length === 0) return '';
  const idx = Math.max(0, Math.min(tabs.length - 1, Number(activeIndex) || 0));
  const tabBtns = tabs.map((tab, i) => {
    const label = String(tab?.title || tab?.pluginName || `扩展 ${i + 1}`).trim();
    return `<button type="button" class="ps-drawer-tab${i === idx ? ' is-active' : ''}" data-plugin-drawer-tab="${i}" aria-selected="${i === idx ? 'true' : 'false'}">${escHtml(label)}</button>`;
  }).join('');
  const bodyHtml = expanded ? `<div class="ps-drawer-body">${renderPluginCardHtml(tabs[idx], { busyKey, compact: true })}</div>` : '';
  return (
    `<div class="ps-drawer-bar"><div class="ps-drawer-tabs" role="tablist" aria-label="插件抽屉">${tabBtns}</div>` +
    `<button type="button" class="ps-drawer-toggle" data-plugin-drawer-toggle="1" aria-expanded="${expanded ? 'true' : 'false'}">${expanded ? '收起' : '展开'}</button></div>${bodyHtml}`
  );
}

export function bindPluginSlotInteractions(rootEl, { isInHost = false, onRunPluginAction, onOpenExternalUrl, onSelectDrawerTab, onToggleDrawer } = {}) {
  if (!rootEl) return;
  for (const btn of rootEl.querySelectorAll('[data-plugin-action]')) {
    btn.addEventListener('click', (e) => {
      e.preventDefault();
      const { pluginId = '', pluginAction: actionId = '', pluginCardId: cardId = '' } = btn.dataset;
      if (pluginId && actionId && typeof onRunPluginAction === 'function') {
        onRunPluginAction({ pluginId, actionId, cardId });
      }
    });
  }
  for (const link of rootEl.querySelectorAll('a[data-plugin-external-url]')) {
    link.addEventListener('click', (e) => {
      const href = link.dataset.pluginExternalUrl || '';
      if (isInHost && window.sidecar?.ui?.openExternal && href && typeof onOpenExternalUrl === 'function') {
        e.preventDefault();
        onOpenExternalUrl(href);
      }
    });
  }
  for (const tabBtn of rootEl.querySelectorAll('[data-plugin-drawer-tab]')) {
    tabBtn.addEventListener('click', () => {
      const idx = Number.parseInt(tabBtn.dataset.pluginDrawerTab || '0', 10);
      if (typeof onSelectDrawerTab === 'function') onSelectDrawerTab(Number.isFinite(idx) ? idx : 0);
    });
  }
  const toggleBtn = rootEl.querySelector('[data-plugin-drawer-toggle]');
  if (toggleBtn && typeof onToggleDrawer === 'function') {
    toggleBtn.addEventListener('click', () => onToggleDrawer());
  }
}
