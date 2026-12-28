/**
 * Frontend View Renderer Facade — Composes modular chrome, queue, decision letter,
 * and overview renderers into a single cohesive controller API.
 */

import { createChromeRenderer } from './render-chrome.js';
import { createDecisionRenderer } from './render-decision.js';
import { createMobileRenderer } from './render-mobile.js';
import { createOverviewRenderer } from './render-overview.js';
import { createQueueRenderer } from './render-queue.js';
import { autoGrowTextarea } from './render-shared.js';

export { autoGrowTextarea };

export function createRenderer({ $, store, api, isInHost, callbacks }) {
  const { state } = store;
  const chrome = createChromeRenderer({ $, store, isInHost, callbacks });
  const queue = createQueueRenderer({ $, store, callbacks });
  const decision = createDecisionRenderer({ $, store, api, isInHost, callbacks });
  const overview = createOverviewRenderer({ $, store, isInHost, callbacks });
  const mobile = createMobileRenderer({ $, store, api, callbacks });

  function renderAll() {
    $('boot-state')?.classList.add('hidden');
    const isMobile = state.layoutMode === 'mobile';
    $('app')?.classList.toggle('is-mobile-mode', isMobile);
    chrome.renderTopbar();

    if (isMobile) {
      $('queue-rail')?.classList.add('hidden');
      $('triage-view')?.classList.add('hidden');
      $('overview-view')?.classList.add('hidden');
      $('empty-state')?.classList.add('hidden');
      $('wide-quicklook')?.classList.add('hidden');
      $('plugin-drawer-wrap')?.classList.add('hidden');
      $('mobile-view')?.classList.remove('hidden');
      mobile.renderMobileView();
      return;
    }

    $('mobile-view')?.classList.add('hidden');
    chrome.renderPluginDrawer();
    chrome.renderUndoBar();
    queue.renderQueueRail();
    queue.renderQueueStrip();

    if (state.viewMode === 'overview') {
      overview.renderOverview();
      return;
    }

    $('overview-view')?.classList.add('hidden');
    if (state.preview && state.preview.source === 'overview') {
      callbacks.onClosePreviewSilent();
    }

    const { item } = store.getActiveDecision();
    if (!item) {
      decision.renderEmptyState();
      return;
    }
    if (state.preview && state.preview.decisionKey !== item.key) {
      if (typeof callbacks.onSyncPreviewForDecision === 'function') {
        callbacks.onSyncPreviewForDecision(item);
      } else {
        callbacks.onClosePreviewSilent();
      }
    }
    decision.renderDecisionLetter(item);
  }

  return {
    ...chrome,
    ...queue,
    ...decision,
    ...overview,
    ...mobile,
    renderAll,
  };
}
