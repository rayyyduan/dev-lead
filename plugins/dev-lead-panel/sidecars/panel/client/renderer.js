/**
 * Frontend View Renderer Facade — Composes modular chrome, queue, decision letter,
 * and overview renderers into a single cohesive controller API.
 */

import { createChromeRenderer } from './render-chrome.js';
import { createDecisionRenderer } from './render-decision.js';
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

  function renderAll() {
    chrome.renderTopbar();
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
    renderAll,
  };
}
