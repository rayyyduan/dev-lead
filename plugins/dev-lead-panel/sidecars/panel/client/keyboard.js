/**
 * Frontend DOM & Keyboard Interaction Wiring — Popover triggers, view tabs,
 * IME-safe composer input, and global triage keyboard shortcuts.
 */

import { autoGrowTextarea } from './renderer.js';

function isEditableFocus() {
  const el = document.activeElement;
  if (!el) return false;
  const tag = el.tagName;
  return tag === 'TEXTAREA' || tag === 'INPUT' || tag === 'SELECT' || el.isContentEditable;
}

export function bindKeyboardAndDomEvents({
  $,
  store,
  wideMq,
  quickLook,
  renderer,
  popovers,
  actions,
}) {
  const { state } = store;

  function bindPopoverToggle(btnId, popId, renderFn) {
    $(btnId)?.addEventListener('click', (e) => {
      e.stopPropagation();
      const pop = $(popId);
      const willOpen = pop.classList.contains('hidden');
      popovers.closeAllPopovers();
      if (willOpen) {
        if (typeof renderFn === 'function') renderFn();
        pop.classList.remove('hidden');
        $(btnId).setAttribute('aria-expanded', 'true');
        if (e.detail === 0) popovers.focusPopoverItem(popId);
      }
    });
  }

  bindPopoverToggle('scope-btn', 'scope-menu', () => renderer.renderScopeMenu());
  bindPopoverToggle('queue-btn', 'queue-popover', () => renderer.renderQueuePopover());
  bindPopoverToggle('inflight-btn', 'inflight-popover', () => renderer.renderInflightPopover());
  bindPopoverToggle('btn-snooze', 'snooze-menu', null);

  $('tab-triage')?.addEventListener('click', () => {
    if (state.viewMode !== 'triage') actions.exitOverview();
  });
  $('tab-overview')?.addEventListener('click', () => {
    if (state.viewMode !== 'overview') actions.enterOverview();
  });
  $('view-tabs')?.addEventListener('keydown', (e) => {
    if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
      e.preventDefault();
      if (state.viewMode === 'triage') {
        actions.enterOverview();
        $('tab-overview')?.focus();
      } else {
        actions.exitOverview();
        $('tab-triage')?.focus();
      }
    }
  });

  $('btn-prev')?.addEventListener('click', () => actions.stepDecision(-1));
  $('btn-next')?.addEventListener('click', () => actions.stepDecision(1));

  $('btn-expand').addEventListener('click', () => {
    const { item } = store.getActiveDecision();
    if (!item) return;
    const draft = store.getDraft(item.key);
    draft.expanded = !draft.expanded;
    renderer.renderDecisionLetter(item);
  });

  $('wide-ql-close').addEventListener('click', () => quickLook.closePreview());
  $('narrow-ql-close').addEventListener('click', () => quickLook.closePreview());

  const composerInput = $('composer-input');
  composerInput.addEventListener('compositionstart', () => { state.isComposing = true; });
  composerInput.addEventListener('compositionend', () => { state.isComposing = false; });
  composerInput.addEventListener('input', () => {
    const { item } = store.getActiveDecision();
    if (!item) return;
    store.getDraft(item.key).note = composerInput.value;
    autoGrowTextarea(composerInput);
    renderer.updateSendButton(item);
  });
  composerInput.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      if (popovers.hasOpenPopover()) {
        e.preventDefault();
        e.stopPropagation();
        popovers.closeAllPopovers();
      } else if (state.preview) {
        e.preventDefault();
        e.stopPropagation();
        quickLook.closePreview();
      } else {
        e.stopPropagation();
        composerInput.blur();
      }
      return;
    }
    if (e.key === 'Enter' && !e.shiftKey) {
      if (state.isComposing || e.isComposing || e.keyCode === 229) return;
      const { item } = store.getActiveDecision();
      if (!item) return;
      const draft = store.getDraft(item.key);
      if (draft.selectedOption || draft.note.trim()) {
        e.preventDefault();
        actions.submitCurrentDecision();
      }
    }
  });

  $('btn-send').addEventListener('click', actions.submitCurrentDecision);
  $('btn-undo').addEventListener('click', actions.undoLatestDecision);

  $('btn-retry').addEventListener('click', () => {
    if (!state.lastError || !state.lastError.retryEntry) return;
    const prevEntry = state.lastError.retryEntry;
    const latestDraft = state.drafts.get(prevEntry.key);
    const entry = {
      ...prevEntry,
      selectedOption: latestDraft ? latestDraft.selectedOption.trim() : prevEntry.selectedOption,
      note: latestDraft ? latestDraft.note.trim() : prevEntry.note,
    };
    renderer.hideErrorToast();
    state.drafts.delete(entry.key);
    actions.commitDecision(entry);
  });
  $('btn-reload')?.addEventListener('click', () => {
    if (typeof actions.reloadPanel === 'function') actions.reloadPanel();
    else window.location.reload();
  });
  $('btn-error-close').addEventListener('click', () => renderer.hideErrorToast());
  $('btn-info-close')?.addEventListener('click', () => renderer.hideInfoToast());

  $('btn-followup').addEventListener('click', (e) => {
    e.stopPropagation();
    const { item } = store.getActiveDecision();
    if (item) actions.focusConversation(item);
  });

  $('snooze-menu').addEventListener('click', (e) => {
    const target = e.target.closest('[data-snooze]');
    if (!target) return;
    actions.snoozeCurrent(target.getAttribute('data-snooze'));
  });

  document.addEventListener('click', (e) => {
    if (!e.target.closest('.menu-anchor')) popovers.closeAllPopovers();
  });

  document.addEventListener('keydown', (e) => {
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    if (state.isComposing || e.isComposing || e.keyCode === 229) return;

    const openPopId = popovers.getOpenPopoverId();
    if (openPopId && !isEditableFocus()) {
      const items = popovers.getPopoverFocusableItems($(openPopId));
      if (items.length > 0 && (e.key === 'ArrowDown' || e.key === 'ArrowUp' || e.key === 'Home' || e.key === 'End')) {
        e.preventDefault();
        const curIdx = items.indexOf(document.activeElement);
        if (e.key === 'Home') popovers.focusPopoverItem(openPopId, 0);
        else if (e.key === 'End') popovers.focusPopoverItem(openPopId, items.length - 1);
        else if (e.key === 'ArrowDown') popovers.focusPopoverItem(openPopId, curIdx === -1 ? 0 : curIdx + 1);
        else popovers.focusPopoverItem(openPopId, curIdx === -1 ? items.length - 1 : curIdx - 1);
        return;
      }
    }

    if (e.key === 'Escape') {
      if (popovers.hasOpenPopover()) {
        e.preventDefault();
        popovers.closeAllPopovers(null, { restoreFocus: true });
      } else if (state.preview) {
        e.preventDefault();
        quickLook.closePreview();
      } else if (state.viewMode === 'overview') {
        e.preventDefault();
        actions.exitOverview();
      }
      return;
    }

    if (openPopId) return;

    if (!isEditableFocus() && state.preview && state.preview.evidence.kind === 'video') {
      const container = wideMq.matches ? $('wide-ql-body') : $('narrow-ql-body');
      const video = container?.querySelector('video');
      if (video) {
        if (e.key === ' ') {
          e.preventDefault();
          if (video.paused) video.play().catch(() => {});
          else video.pause();
          return;
        }
        if (e.key === 'ArrowLeft') {
          e.preventDefault();
          video.currentTime = Math.max(0, video.currentTime - 5);
          return;
        }
        if (e.key === 'ArrowRight') {
          e.preventDefault();
          video.currentTime = Math.min(video.duration || Infinity, video.currentTime + 5);
          return;
        }
      }
    }

    if (!isEditableFocus() && state.preview && state.preview.evidence.kind === 'image') {
      if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
        const { item } = store.getActiveDecision();
        if (item) {
          const imgIndices = item.evidences.map((ev, i) => (ev.kind === 'image' ? i : -1)).filter((i) => i !== -1);
          if (imgIndices.length > 1) {
            const pos = imgIndices.indexOf(state.preview.evidenceIndex);
            const nextPos =
              e.key === 'ArrowRight'
                ? (pos + 1) % imgIndices.length
                : (pos - 1 + imgIndices.length) % imgIndices.length;
            e.preventDefault();
            quickLook.openEvidence(item, imgIndices[nextPos]);
            return;
          }
        }
      }
    }

    if (isEditableFocus()) return;
    const key = e.key.toLowerCase();

    if (key === 'z') {
      if (state.pendingUndos.length > 0) {
        e.preventDefault();
        actions.undoLatestDecision();
      }
      return;
    }
    if (key === 'o') {
      e.preventDefault();
      actions.toggleOverview();
      return;
    }
    if (state.viewMode === 'overview') {
      if (key === 'j' || e.key === 'ArrowDown') {
        e.preventDefault();
        actions.stepOverviewRow?.(1);
      } else if (key === 'k' || e.key === 'ArrowUp') {
        e.preventDefault();
        actions.stepOverviewRow?.(-1);
      } else if (e.key === 'ArrowRight' || key === 'l') {
        e.preventDefault();
        actions.expandOrDescendOverviewRow?.();
      } else if (e.key === 'ArrowLeft' || key === 'h') {
        e.preventDefault();
        actions.collapseOrAscendOverviewRow?.();
      } else if (e.key === 'Enter' || e.key === ' ') {
        const activeTag = document.activeElement?.tagName;
        if (activeTag === 'BUTTON' || activeTag === 'A' || activeTag === 'SELECT') return;
        e.preventDefault();
        actions.openFocusedOverviewDrawer?.({ toggle: e.key === ' ' });
      }
      return;
    }

    const { item } = store.getActiveDecision();
    if (!item) return;

    if (key === 'j') {
      e.preventDefault();
      actions.stepDecision(1);
    } else if (key === 'k') {
      e.preventDefault();
      actions.stepDecision(-1);
    } else if (key === '1' || key === '2' || key === '3') {
      const idx = Number(key) - 1;
      if (item.options && item.options[idx]) {
        e.preventDefault();
        actions.toggleOption(item, item.options[idx].label, { focusInput: false });
      }
    } else if (e.key === 'Enter') {
      const activeTag = document.activeElement?.tagName;
      if (activeTag === 'BUTTON' || activeTag === 'A') return;
      const draft = store.getDraft(item.key);
      if (draft.selectedOption || draft.note.trim()) {
        e.preventDefault();
        actions.submitCurrentDecision();
      }
    } else if (key === 'e') {
      const reportIdx = item.evidences.findIndex((ev) => ev.kind === 'report');
      const targetIdx = reportIdx !== -1 ? reportIdx : item.evidences.length > 0 ? 0 : -1;
      if (targetIdx !== -1) {
        e.preventDefault();
        quickLook.openEvidence(item, targetIdx);
      }
    } else if (key === 'r') {
      const videoIdx = item.evidences.findIndex((ev) => ev.kind === 'video');
      const fallbackIdx = videoIdx !== -1 ? videoIdx : item.evidences.findIndex((ev) => ev.kind === 'image');
      if (fallbackIdx !== -1) {
        e.preventDefault();
        quickLook.openEvidence(item, fallbackIdx);
      }
    }
  });
}
