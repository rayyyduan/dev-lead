/**
 * Frontend Quick Look Controller — Right-side wide split pane (>= 900px; 3-col >= 1180px)
 * & narrow pinned-composer overlay (< 900px) with smooth decision-switch preview sync
 * for video (Range 206), image gallery, and live-refreshing Markdown reports.
 */

import { escHtml, renderSafeMarkdown } from './format.js';
import { renderTaskDrawerContent } from './overview-drawer.js';

export function findPreviewableEvidenceIndex(item, preferredKind = null) {
  const list = Array.isArray(item?.evidences) ? item.evidences : [];
  if (list.length === 0) return -1;
  if (preferredKind && preferredKind !== 'link') {
    const preferredIdx = list.findIndex((ev) => ev && ev.kind === preferredKind);
    if (preferredIdx !== -1) return preferredIdx;
  }
  return list.findIndex((ev) => ev && ev.kind !== 'link');
}

export function createQuickLookController({ $, store, api, wideMq, isInHost, openExternalUrl, onAfterChange }) {
  const { state } = store;

  function saveCurrentPreviewPosition() {
    if (!state.preview) return;
    const container = wideMq.matches ? $('wide-ql-body') : $('narrow-ql-body');
    const url = state.preview.fileUrl;
    if (!container || !url) return;
    const video = container.querySelector('video');
    if (video && Number.isFinite(video.currentTime)) {
      state.videoTimes.set(url, video.currentTime);
    } else if (state.preview.evidence.kind === 'report') {
      state.reportScrolls.set(url, container.scrollTop);
    }
  }

  function mountNarrowPaneForCurrentView() {
    const narrowPane = $('narrow-quicklook');
    const triage = $('triage-view');
    const overview = $('overview-view');
    const targetParent = state.viewMode === 'overview' && overview ? overview : $('letter-stage');
    if (targetParent && narrowPane.parentElement !== targetParent) {
      targetParent.prepend(narrowPane);
    }
    if (state.viewMode === 'overview' && overview) {
      triage?.classList.remove('has-narrow-preview');
      overview.classList.add('has-narrow-preview');
    } else {
      overview?.classList.remove('has-narrow-preview');
      triage?.classList.add('has-narrow-preview');
    }
  }

  function closePreview({ rerender = true } = {}) {
    saveCurrentPreviewPosition();
    if (!state.preview) return;
    state.preview = null;
    $('wide-quicklook').classList.add('hidden');
    $('narrow-quicklook').classList.add('hidden');
    $('workspace').classList.remove('has-wide-preview');
    $('triage-view')?.classList.remove('has-narrow-preview');
    $('overview-view')?.classList.remove('has-narrow-preview');
    $('wide-ql-body').textContent = '';
    $('narrow-ql-body').textContent = '';
    if (rerender) {
      onAfterChange({ restoreLetterScroll: true });
    }
  }

  async function renderPreview() {
    const prev = state.preview;
    if (!prev) return;

    const isWide = wideMq.matches;
    const widePane = $('wide-quicklook');
    const narrowPane = $('narrow-quicklook');
    const workspace = $('workspace');
    const triage = $('triage-view');
    const overview = $('overview-view');

    if (isWide) {
      narrowPane.classList.add('hidden');
      triage?.classList.remove('has-narrow-preview');
      overview?.classList.remove('has-narrow-preview');
      widePane.classList.remove('hidden');
      workspace.classList.add('has-wide-preview');
    } else {
      widePane.classList.add('hidden');
      workspace.classList.remove('has-wide-preview');
      mountNarrowPaneForCurrentView();
      narrowPane.classList.remove('hidden');
    }

    const labelEl = isWide ? $('wide-ql-label') : $('narrow-ql-label');
    const controlsEl = isWide ? $('wide-ql-controls') : $('narrow-ql-controls');
    const bodyEl = isWide ? $('wide-ql-body') : $('narrow-ql-body');

    if (!isWide) {
      const decTitleEl = $('narrow-ql-decision');
      if (decTitleEl) {
        decTitleEl.textContent = prev.decisionTitle || '';
        decTitleEl.title = prev.decisionTitle || '';
      }
      const backLabel = state.viewMode === 'overview' ? '返回在途总览' : '返回决策信';
      const backTextEl = $('narrow-ql-back-text');
      if (backTextEl) backTextEl.textContent = backLabel;
      const closeBtn = $('narrow-ql-close');
      if (closeBtn) {
        closeBtn.setAttribute('aria-label', backLabel);
        closeBtn.title = `${backLabel} (Esc)`;
      }
    }

    let headerLabel = prev.evidence.label;
    if (isWide && prev.evidence.kind === 'report') {
      const rawTarget = String(prev.evidence.rawTarget || prev.evidence.path || '');
      const fileName = rawTarget.split('/').pop() || '';
      if (fileName && fileName !== headerLabel && !headerLabel.includes(fileName)) {
        headerLabel = `${headerLabel} · ${fileName}`;
      }
    }
    labelEl.textContent = headerLabel;
    labelEl.title = headerLabel;
    controlsEl.textContent = '';
    bodyEl.textContent = '';
    bodyEl.className = 'ql-body';

    if (prev.evidence.kind === 'task_drawer') {
      renderTaskDrawerContent({
        bodyEl,
        controlsEl,
        labelEl,
        task: prev.task,
        forest: prev.forest,
        callbacks: prev.drawerCallbacks || {},
      });
      return;
    }

    if (prev.returnToTaskId && prev.drawerCallbacks?.onSelectOverviewTask) {
      const backBtn = document.createElement('button');
      backBtn.type = 'button';
      backBtn.className = 'ql-ctrl-btn';
      backBtn.textContent = '← 任务详情';
      backBtn.addEventListener('click', () => prev.drawerCallbacks.onSelectOverviewTask(prev.returnToTaskId, { openDrawer: true }));
      controlsEl.appendChild(backBtn);
    }

    if (prev.evidence.kind === 'video') {
      const video = document.createElement('video');
      video.className = 'ql-video';
      video.controls = true;
      video.playsInline = true;
      video.muted = true;
      video.autoplay = true;
      video.preload = 'metadata';
      video.src = prev.fileUrl;

      const savedTime = state.videoTimes.get(prev.fileUrl);
      if (savedTime && savedTime > 0) {
        video.addEventListener(
          'loadedmetadata',
          () => {
            if (savedTime < video.duration) video.currentTime = savedTime;
          },
          { once: true },
        );
      }

      const speeds = [1, 1.5, 2];
      let speedIdx = 0;
      const speedBtn = document.createElement('button');
      speedBtn.type = 'button';
      speedBtn.className = 'ql-ctrl-btn num';
      speedBtn.textContent = '1x';
      speedBtn.title = '切换倍速';
      speedBtn.addEventListener('click', () => {
        speedIdx = (speedIdx + 1) % speeds.length;
        video.playbackRate = speeds[speedIdx];
        speedBtn.textContent = `${speeds[speedIdx]}x`;
      });
      controlsEl.appendChild(speedBtn);

      const zoomBtn = document.createElement('button');
      zoomBtn.type = 'button';
      zoomBtn.className = 'ql-ctrl-btn';
      zoomBtn.textContent = '放大';
      zoomBtn.addEventListener('click', () => {
        const zoomed = video.classList.toggle('is-zoomed');
        zoomBtn.classList.toggle('is-active', zoomed);
        zoomBtn.textContent = zoomed ? '适应' : '放大';
      });
      controlsEl.appendChild(zoomBtn);

      bodyEl.appendChild(video);
      return;
    }

    if (prev.evidence.kind === 'image') {
      const img = document.createElement('img');
      img.className = 'ql-image';
      img.alt = prev.evidence.label;
      img.src = prev.fileUrl;
      img.addEventListener('click', () => img.classList.toggle('is-zoomed'));
      bodyEl.appendChild(img);
      return;
    }

    // Report (.md / text)
    bodyEl.classList.add('is-report');
    const cached = state.reportCache.get(prev.fileUrl);
    if (cached !== undefined) {
      const wrapper = document.createElement('div');
      wrapper.className = 'md-view';
      wrapper.innerHTML = renderSafeMarkdown(cached);
      bodyEl.appendChild(wrapper);
      const savedScroll = state.reportScrolls.get(prev.fileUrl);
      if (savedScroll) bodyEl.scrollTop = savedScroll;
      return;
    }

    bodyEl.innerHTML = '<div class="ql-loading">正在加载详报…</div>';
    try {
      const text = await api.fetchTextFile(prev.fileUrl);
      state.reportCache.set(prev.fileUrl, text);
      if (!state.preview || state.preview.fileUrl !== prev.fileUrl) return;
      bodyEl.textContent = '';
      const wrapper = document.createElement('div');
      wrapper.className = 'md-view';
      wrapper.innerHTML = renderSafeMarkdown(text);
      bodyEl.appendChild(wrapper);
      const savedScroll = state.reportScrolls.get(prev.fileUrl);
      if (savedScroll) bodyEl.scrollTop = savedScroll;
    } catch (err) {
      if (!state.preview || state.preview.fileUrl !== prev.fileUrl) return;
      bodyEl.innerHTML = `<div class="ql-error">无法加载文件（${escHtml(err.message || err)}）</div>`;
    }
  }

  async function openEvidence(item, idx) {
    const ev = item.evidences[idx];
    if (!ev) return;

    if (ev.kind === 'link' && ev.url) {
      openExternalUrl(ev.url);
      return;
    }

    if (state.preview && state.preview.source !== 'overview' && state.preview.decisionKey === item.key && state.preview.evidenceIndex === idx) {
      closePreview();
      return;
    }

    if (!wideMq.matches && ev.kind === 'report' && isInHost && window.sidecar?.ui?.toggleAuxPane && ev.fileUri) {
      try {
        window.sidecar.ui.toggleAuxPane({ tabType: 'fileView', uri: ev.fileUri });
        return;
      } catch {
        // Fall back to narrow Quick Look overlay below.
      }
    }

    saveCurrentPreviewPosition();
    const scroller = $('letter-scroll');
    if (scroller && !state.preview) {
      state.letterScrollTop = scroller.scrollTop;
    }
    const rawPath = ev.rawTarget || ev.path || '';
    const fileUrl = api.buildFileUrl(item.leadName, rawPath);
    state.preview = {
      source: 'triage',
      decisionKey: item.key,
      decisionTitle: item.title,
      evidenceIndex: idx,
      evidence: ev,
      fileUrl,
    };

    renderPreview();
    onAfterChange({ restoreLetterScroll: false });
  }

  /**
   * Smoothly follow the newly selected decision when Quick Look is already open:
   * auto-switch to its first previewable evidence, or gracefully close if none exist.
   */
  function syncPreviewForDecision(item) {
    if (!state.preview || state.preview.source !== 'triage') return false;
    if (!item) {
      closePreview({ rerender: false });
      return false;
    }
    if (state.preview.decisionKey === item.key) return true;

    const preferredKind = state.preview.evidence?.kind || null;
    const nextIdx = findPreviewableEvidenceIndex(item, preferredKind);
    if (nextIdx === -1) {
      closePreview({ rerender: false });
      return false;
    }

    saveCurrentPreviewPosition();
    const ev = item.evidences[nextIdx];
    const rawPath = ev.rawTarget || ev.path || '';
    const fileUrl = api.buildFileUrl(item.leadName, rawPath);
    state.preview = {
      source: 'triage',
      decisionKey: item.key,
      decisionTitle: item.title,
      evidenceIndex: nextIdx,
      evidence: ev,
      fileUrl,
    };
    renderPreview();
    return true;
  }

  async function openReport({ leadName, reportPath, title = '', label = '详报', returnToTaskId = '', drawerCallbacks = null }) {
    if (!leadName || !reportPath) return;
    const previewKey = `overview::${leadName}::${reportPath}`;

    if (state.preview && state.preview.source === 'overview' && state.preview.decisionKey === previewKey) {
      closePreview();
      return;
    }

    saveCurrentPreviewPosition();
    const overviewScroller = $('overview-scroll');
    if (overviewScroller && !state.preview) {
      state.overviewScrollTop = overviewScroller.scrollTop;
    }

    const fileUrl = api.buildFileUrl(leadName, reportPath);
    state.preview = {
      source: 'overview',
      decisionKey: previewKey,
      decisionTitle: title || leadName,
      evidenceIndex: -1,
      evidence: {
        kind: 'report',
        label: label || reportPath.split('/').pop() || '详报',
        rawTarget: reportPath,
      },
      fileUrl,
      returnToTaskId: returnToTaskId || '',
      drawerCallbacks: drawerCallbacks || null,
    };

    renderPreview();
    onAfterChange({ restoreLetterScroll: false });
  }

  function openTaskDrawer({ task, forest, drawerCallbacks = {} } = {}) {
    if (!task) return;
    const previewKey = `overview-task::${task.id}`;
    saveCurrentPreviewPosition();
    const overviewScroller = $('overview-scroll');
    if (overviewScroller && !state.preview) {
      state.overviewScrollTop = overviewScroller.scrollTop;
    }
    state.preview = {
      source: 'overview',
      decisionKey: previewKey,
      decisionTitle: task.title || task.taskId || '',
      evidenceIndex: -1,
      evidence: {
        kind: 'task_drawer',
        label: task.title || task.taskId || '任务详情',
      },
      task,
      forest,
      drawerCallbacks,
      fileUrl: '',
    };
    renderPreview();
    onAfterChange({ restoreLetterScroll: false });
  }

  function refreshActiveReportIfOpen() {
    if (!state.preview || state.preview.evidence.kind !== 'report') return;
    saveCurrentPreviewPosition();
    renderPreview();
  }

  wideMq.addEventListener('change', () => {
    if (state.preview) renderPreview();
  });

  return {
    openEvidence,
    openReport,
    openTaskDrawer,
    syncPreviewForDecision,
    closePreview,
    renderPreview,
    refreshActiveReportIfOpen,
  };
}
