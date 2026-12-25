/**
 * Frontend Popover, External Link & Clipboard Helpers.
 */

export const POPOVER_IDS = ['scope-menu', 'queue-popover', 'inflight-popover', 'snooze-menu', 'followup-hint'];

const POPOVER_TRIGGERS = {
  'scope-menu': 'scope-btn',
  'queue-popover': 'queue-btn',
  'inflight-popover': 'inflight-btn',
  'snooze-menu': 'btn-snooze',
};

export function openExternalUrl(url, { isInHost }) {
  if (!url || !/^https?:\/\//i.test(url)) return;
  if (isInHost && window.sidecar?.ui?.openExternal) {
    window.sidecar.ui.openExternal(url);
    return;
  }
  window.open(url, '_blank', 'noopener,noreferrer');
}

export async function copyTextQuietly(text) {
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fallback below.
  }
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.cssText = 'position:fixed;opacity:0;pointer-events:none';
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand('copy');
    ta.remove();
    return ok;
  } catch {
    return false;
  }
}

export function createPopoverController({ $ }) {
  function getOpenPopoverId() {
    return (
      POPOVER_IDS.find((id) => {
        const el = $(id);
        return el && !el.classList.contains('hidden');
      }) || null
    );
  }

  function getPopoverFocusableItems(popEl) {
    if (!popEl) return [];
    return [...popEl.querySelectorAll('button:not(:disabled)')];
  }

  function focusPopoverItem(popId, preferredIndex = null) {
    const popEl = $(popId);
    const items = getPopoverFocusableItems(popEl);
    if (items.length === 0) return;
    let targetIdx = preferredIndex;
    if (targetIdx === null) {
      const activeIdx = items.findIndex((el) => el.classList.contains('is-current') || el.classList.contains('is-active'));
      targetIdx = activeIdx !== -1 ? activeIdx : 0;
    }
    const clamped = ((targetIdx % items.length) + items.length) % items.length;
    items[clamped].focus();
  }

  function closeAllPopovers(exceptId = null, { restoreFocus = false } = {}) {
    const openId = restoreFocus ? getOpenPopoverId() : null;
    const openEl = openId ? $(openId) : null;
    const hadFocusInside = Boolean(openEl && openEl.contains(document.activeElement));

    for (const id of POPOVER_IDS) {
      if (id === exceptId) continue;
      const el = $(id);
      if (el) el.classList.add('hidden');
    }
    if (exceptId !== 'scope-menu') $('scope-btn')?.setAttribute('aria-expanded', 'false');
    if (exceptId !== 'queue-popover') $('queue-btn')?.setAttribute('aria-expanded', 'false');
    if (exceptId !== 'inflight-popover') $('inflight-btn')?.setAttribute('aria-expanded', 'false');
    if (exceptId !== 'snooze-menu') $('btn-snooze')?.setAttribute('aria-expanded', 'false');

    if (restoreFocus && hadFocusInside && openId && openId !== exceptId && POPOVER_TRIGGERS[openId]) {
      $(POPOVER_TRIGGERS[openId])?.focus();
    }
  }

  function hasOpenPopover() {
    return Boolean(getOpenPopoverId());
  }

  return {
    getOpenPopoverId,
    getPopoverFocusableItems,
    focusPopoverItem,
    closeAllPopovers,
    hasOpenPopover,
  };
}
