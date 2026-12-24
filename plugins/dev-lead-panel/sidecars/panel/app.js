(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);

  // ---------- Environment & Auth Token ----------
  const rawSearch =
    (typeof window.__ANTIGRAVITY_SIDECAR_SEARCH__ === 'string' && window.__ANTIGRAVITY_SIDECAR_SEARCH__) ||
    window.location.search ||
    '';
  const urlParams = new URLSearchParams(
    rawSearch.startsWith('?') ? rawSearch : rawSearch ? `?${rawSearch}` : '',
  );
  const injectedConfig =
    typeof window.__ANTIGRAVITY_SIDECAR_CONFIG__ === 'object' && window.__ANTIGRAVITY_SIDECAR_CONFIG__
      ? window.__ANTIGRAVITY_SIDECAR_CONFIG__
      : null;

  const isInHost = (() => {
    try {
      return window.parent && window.parent !== window;
    } catch {
      return true;
    }
  })();

  let authToken =
    (injectedConfig && typeof injectedConfig.token === 'string' ? injectedConfig.token : '') ||
    (window.sidecar && typeof window.sidecar.token === 'string' ? window.sidecar.token : '') ||
    urlParams.get('token') ||
    '';

  const getConvId = () =>
    (window.sidecar && window.sidecar.conversationId) || urlParams.get('conversationId') || '';

  const sidecarFetch = (url, opts = {}) => {
    if (window.sidecar && typeof window.sidecar.fetch === 'function') {
      return window.sidecar.fetch(url, opts);
    }
    const headers = new Headers(opts.headers || {});
    if (authToken) headers.set('X-Sidecar-Token', authToken);
    if (opts.body && !headers.has('Content-Type')) {
      headers.set('Content-Type', 'application/json');
    }
    return fetch(url, { ...opts, headers });
  };

  function extractTokenFromPanelUrl(panelUrl) {
    if (!panelUrl) return '';
    try {
      return new URL(panelUrl).searchParams.get('token') || '';
    } catch {
      return '';
    }
  }

  function buildFileUrl(leadName, rawPath) {
    const q = new URLSearchParams();
    q.set('lead', leadName);
    q.set('path', rawPath);
    if (authToken) q.set('token', authToken);
    return `/api/file?${q.toString()}`;
  }

  // ---------- Theme Sync (Host theme-change + prefers-color-scheme) ----------
  const lightMedia = window.matchMedia('(prefers-color-scheme: light)');

  function syncTheme() {
    const hostBg = document.documentElement.style.getPropertyValue('--background').trim();
    if (hostBg) {
      const probe = document.createElement('span');
      probe.style.cssText = 'position:absolute;visibility:hidden;color:var(--background)';
      document.documentElement.appendChild(probe);
      const computed = getComputedStyle(probe).color;
      probe.remove();
      const nums = (computed.match(/[\d.]+/g) || []).map(Number);
      if (nums.length >= 3) {
        const scale = computed.startsWith('color(') ? 1 : 255;
        const [r, g, b] = nums.slice(0, 3).map((v) => v / scale);
        const lum = 0.2126 * r + 0.7152 * g + 0.0722 * b;
        document.documentElement.dataset.theme = lum < 0.5 ? 'dark' : 'light';
        return;
      }
    }
    // Standalone default: follow OS light preference, dark (#111214) by default
    document.documentElement.dataset.theme = lightMedia.matches ? 'light' : 'dark';
  }

  syncTheme();
  new MutationObserver(syncTheme).observe(document.documentElement, {
    attributes: true,
    attributeFilter: ['style'],
  });
  window.addEventListener('message', (event) => {
    if (event.data && event.data.type === 'theme-change') {
      // preload.js applies vars in its own listener; defer slightly to read final style
      queueMicrotask(syncTheme);
    }
  });
  if (typeof lightMedia.addEventListener === 'function') {
    lightMedia.addEventListener('change', syncTheme);
  }

  // ---------- State ----------
  const WIDE_MQ = window.matchMedia('(min-width: 780px)');
  const UNDO_WINDOW_MS = 5000;
  const SLOW_CONFIRM_MS = 30_000;
  const SCOPE_STORAGE_KEY = 'devLeadPanel.scopeChoice.v1';

  const state = {
    scope: 'auto', // 'auto' | 'current' | 'all' | 'lead'
    selectedLead: '',
    userChoseScope: false,
    currentLead: null,
    panelUrl: '',
    instances: [],
    rawDecisions: [],
    snoozedCount: 0,
    snoozedItems: [],
    nextSnoozeUntilMs: null,
    totalPendingAll: 0,
    otherInstancesPendingCount: 0,
    activeKey: null,
    drafts: new Map(), // key -> { selectedOption, note, expanded }
    pendingUndos: [], // [{ key, item, selectedOption, note, expiresAt, timerId }]
    inFlight: new Map(), // key -> { key, item, selectedOption, note, sentAt }
    lastError: null, // { item, selectedOption, note, message }
    preview: null, // { decisionKey, decisionTitle, evidenceIndex, evidence, fileUrl }
    letterScrollTop: 0,
    videoTimes: new Map(), // url -> seconds
    reportScrolls: new Map(), // url -> scrollTop
    reportCache: new Map(), // url -> markdown text
    sse: null,
    sseRetryTimer: null,
    isComposing: false,
    isTransitioning: false,
  };

  try {
    const saved = localStorage.getItem(SCOPE_STORAGE_KEY);
    if (saved) {
      const parsed = JSON.parse(saved);
      if (parsed && (parsed.scope === 'current' || parsed.scope === 'all' || parsed.scope === 'lead')) {
        state.scope = parsed.scope;
        state.selectedLead = parsed.selectedLead || '';
        state.userChoseScope = true;
      }
    }
  } catch {
    // Ignore storage errors inside restricted webviews.
  }

  function persistScopeChoice() {
    try {
      localStorage.setItem(
        SCOPE_STORAGE_KEY,
        JSON.stringify({ scope: state.scope, selectedLead: state.selectedLead }),
      );
    } catch {
      // Ignore storage errors.
    }
  }

  // ---------- Formatting & Safe Escaping ----------
  function escHtml(str) {
    return String(str ?? '').replace(/[&<>"']/g, (ch) => {
      switch (ch) {
        case '&': return '&amp;';
        case '<': return '&lt;';
        case '>': return '&gt;';
        case '"': return '&quot;';
        case "'": return '&#39;';
        default: return ch;
      }
    });
  }

  function formatWait(sinceMs, nowMs = Date.now(), { verbose = false } = {}) {
    const diffMs = Math.max(0, nowMs - (sinceMs || nowMs));
    const totalMin = Math.floor(diffMs / 60_000);
    const isOverdue = totalMin >= 30;
    const isUrgent = totalMin >= 120;

    let label = '';
    if (totalMin < 1) {
      label = '刚刚';
    } else if (totalMin < 60) {
      label = `${totalMin}min`;
    } else if (totalMin < 24 * 60) {
      const h = Math.floor(totalMin / 60);
      const m = totalMin % 60;
      const core = m > 0 ? `${h}h${m}m` : `${h}h`;
      label = verbose && isUrgent ? `已等待 ${core}` : core;
    } else {
      const d = Math.floor(totalMin / (24 * 60));
      const h = Math.floor((totalMin % (24 * 60)) / 60);
      const core = h > 0 ? `${d}d${h}h` : `${d}d`;
      label = verbose ? `已等待 ${core}` : core;
    }
    return { label, isOverdue, isUrgent };
  }

  function formatClock(ms) {
    const d = new Date(ms);
    const now = new Date();
    const hh = String(d.getHours()).padStart(2, '0');
    const mm = String(d.getMinutes()).padStart(2, '0');
    const sameDay =
      d.getFullYear() === now.getFullYear() &&
      d.getMonth() === now.getMonth() &&
      d.getDate() === now.getDate();
    if (sameDay) return `${hh}:${mm}`;
    return `明天 ${hh}:${mm}`;
  }

  function openExternalUrl(url) {
    if (!url || !/^https?:\/\//i.test(url)) return;
    if (isInHost && window.sidecar?.ui?.openExternal) {
      window.sidecar.ui.openExternal(url);
      return;
    }
    window.open(url, '_blank', 'noopener,noreferrer');
  }

  // ---------- Safe Markdown Renderer (for Quick Look Report Preview) ----------
  function renderSafeInline(escapedText) {
    // Input is ALREADY HTML-escaped via escHtml!
    let out = escapedText;
    // Inline code first (protect content inside backticks)
    const codeSlots = [];
    out = out.replace(/`([^`\n]+)`/g, (_, code) => {
      const idx = codeSlots.length;
      codeSlots.push(`<code>${code}</code>`);
      return `\u0000CODE${idx}\u0000`;
    });
    // Links (only allow http/https)
    out = out.replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, (_, label, href) => {
      return `<a href="${href}" target="_blank" rel="noopener noreferrer">${label}</a>`;
    });
    // Bold & italic
    out = out.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    out = out.replace(/(^|[\s(])\*([^*\n]+)\*(?=[\s).,!?:;]|$)/g, '$1<em>$2</em>');
    // Restore inline code slots
    out = out.replace(/\u0000CODE(\d+)\u0000/g, (_, i) => codeSlots[Number(i)]);
    return out;
  }

  function renderSafeMarkdown(rawMd) {
    const lines = String(rawMd || '').replace(/\r\n?/g, '\n').split('\n');
    const out = [];
    let i = 0;

    while (i < lines.length) {
      const line = lines[i];

      // Fenced code block
      const fence = /^```([A-Za-z0-9_-]*)\s*$/.exec(line);
      if (fence) {
        const codeLines = [];
        i += 1;
        while (i < lines.length && !/^```\s*$/.test(lines[i])) {
          codeLines.push(lines[i]);
          i += 1;
        }
        i += 1;
        out.push(`<pre><code>${escHtml(codeLines.join('\n'))}</code></pre>`);
        continue;
      }

      if (!line.trim()) {
        i += 1;
        continue;
      }

      // Heading
      const heading = /^(#{1,4})\s+(.+)$/.exec(line);
      if (heading) {
        const lvl = heading[1].length;
        out.push(`<h${lvl}>${renderSafeInline(escHtml(heading[2].trim()))}</h${lvl}>`);
        i += 1;
        continue;
      }

      // Horizontal rule
      if (/^([-*_])\1{2,}\s*$/.test(line.trim())) {
        out.push('<hr>');
        i += 1;
        continue;
      }

      // Blockquote
      if (/^>\s?/.test(line)) {
        const qLines = [];
        while (i < lines.length && /^>\s?/.test(lines[i])) {
          qLines.push(lines[i].replace(/^>\s?/, ''));
          i += 1;
        }
        out.push(`<blockquote>${renderSafeInline(escHtml(qLines.join('\n'))).replace(/\n/g, '<br>')}</blockquote>`);
        continue;
      }

      // Simple Markdown table
      if (line.includes('|') && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])) {
        const parseCells = (row) =>
          row
            .trim()
            .replace(/^\|/, '')
            .replace(/\|$/, '')
            .split('|')
            .map((c) => renderSafeInline(escHtml(c.trim())));
        const headers = parseCells(line);
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].includes('|') && lines[i].trim()) {
          rows.push(parseCells(lines[i]));
          i += 1;
        }
        const thead = `<thead><tr>${headers.map((h) => `<th>${h}</th>`).join('')}</tr></thead>`;
        const tbody = `<tbody>${rows.map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join('')}</tr>`).join('')}</tbody>`;
        out.push(`<div class="md-table-wrap"><table>${thead}${tbody}</table></div>`);
        continue;
      }

      // Unordered list
      if (/^\s*[-*]\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
          items.push(lines[i].replace(/^\s*[-*]\s+/, ''));
          i += 1;
        }
        out.push(`<ul>${items.map((it) => `<li>${renderSafeInline(escHtml(it))}</li>`).join('')}</ul>`);
        continue;
      }

      // Ordered list
      if (/^\s*\d+\.\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
          items.push(lines[i].replace(/^\s*\d+\.\s+/, ''));
          i += 1;
        }
        out.push(`<ol>${items.map((it) => `<li>${renderSafeInline(escHtml(it))}</li>`).join('')}</ol>`);
        continue;
      }

      // Paragraph
      const pLines = [];
      while (
        i < lines.length &&
        lines[i].trim() &&
        !/^(#{1,4}\s+|```|>\s?|\s*[-*]\s+|\s*\d+\.\s+|([-*_])\2{2,}\s*$)/.test(lines[i])
      ) {
        pLines.push(lines[i]);
        i += 1;
      }
      out.push(`<p>${renderSafeInline(escHtml(pLines.join('\n'))).replace(/\n/g, '<br>')}</p>`);
    }

    return out.join('\n');
  }

  // ---------- Visible Queue Computation ----------
  function getHiddenKeys() {
    const hidden = new Set();
    for (const u of state.pendingUndos) hidden.add(u.key);
    for (const k of state.inFlight.keys()) hidden.add(k);
    return hidden;
  }

  function getVisibleDecisions() {
    const hidden = getHiddenKeys();
    return state.rawDecisions.filter((d) => !hidden.has(d.key));
  }

  function getActiveDecision() {
    const list = getVisibleDecisions();
    if (list.length === 0) return { list, index: -1, item: null };
    let idx = list.findIndex((d) => d.key === state.activeKey);
    if (idx === -1) {
      idx = 0;
      state.activeKey = list[0].key;
    }
    return { list, index: idx, item: list[idx] };
  }

  function getDraft(key) {
    if (!state.drafts.has(key)) {
      state.drafts.set(key, { selectedOption: '', note: '', expanded: false });
    }
    return state.drafts.get(key);
  }

  // ---------- API & SSE ----------
  async function fetchDecisions({ silent = false } = {}) {
    const convId = getConvId();
    const q = new URLSearchParams();
    if (convId) q.set('conversationId', convId);

    if (state.scope === 'lead' && state.selectedLead) {
      q.set('lead', state.selectedLead);
    } else if (state.scope === 'current' || state.scope === 'all') {
      q.set('scope', state.scope);
    } else {
      // Auto default: inside AGY host -> server picks 'current' if bound, else 'all';
      // in standalone browser -> always 'all'
      if (!isInHost || !convId) {
        q.set('scope', 'all');
      }
    }

    try {
      const res = await sidecarFetch(`/api/decisions?${q.toString()}`, { method: 'GET' });
      const data = await res.json();
      if (!res.ok || !data.ok) {
        throw new Error(data.error || `HTTP ${res.status}`);
      }

      if (!authToken && data.panelUrl) {
        authToken = extractTokenFromPanelUrl(data.panelUrl);
      }

      state.currentLead = data.currentLead || null;
      state.panelUrl = data.panelUrl || '';
      state.instances = data.instances || [];
      state.rawDecisions = data.decisions || [];
      state.snoozedCount = data.snoozedCount || 0;
      state.snoozedItems = data.snoozedItems || [];
      state.nextSnoozeUntilMs = data.nextSnoozeUntilMs || null;
      state.totalPendingAll = data.totalPendingAll || 0;
      state.otherInstancesPendingCount = data.otherInstancesPendingCount || 0;

      // Resolve auto scope after first response
      if (state.scope === 'auto') {
        state.scope = isInHost && state.currentLead ? 'current' : 'all';
      } else if (state.scope === 'current' && !state.currentLead) {
        state.scope = 'all';
      } else if (state.scope === 'lead' && !state.instances.some((i) => i.name === state.selectedLead)) {
        state.scope = state.currentLead && isInHost ? 'current' : 'all';
        state.selectedLead = '';
      }

      // Reconcile in-flight items: once an item disappears from state.md, clear silently
      const liveKeys = new Set(state.rawDecisions.map((d) => d.key));
      for (const key of [...state.inFlight.keys()]) {
        if (!liveKeys.has(key)) {
          state.inFlight.delete(key);
        }
      }

      ensureSseConnected();
      renderAll();
    } catch (err) {
      if (!silent) {
        showErrorToast(`加载失败：${err.message || err}`, null);
      }
    }
  }

  function ensureSseConnected() {
    if (state.sse) return;
    const q = new URLSearchParams();
    if (authToken) q.set('token', authToken);
    const url = q.toString() ? `/api/events?${q.toString()}` : '/api/events';

    try {
      const es = new EventSource(url);
      state.sse = es;
      es.addEventListener('decisions_updated', () => {
        fetchDecisions({ silent: true });
      });
      es.onerror = () => {
        if (state.sse === es) {
          es.close();
          state.sse = null;
          if (!state.sseRetryTimer) {
            state.sseRetryTimer = setTimeout(() => {
              state.sseRetryTimer = null;
              ensureSseConnected();
            }, 3000);
          }
        }
      };
    } catch {
      // EventSource unavailable; fallback poll remains active.
    }
  }

  // ---------- Popover Management ----------
  const POPOVER_IDS = ['scope-menu', 'queue-popover', 'inflight-popover', 'snooze-menu', 'followup-hint'];

  function closeAllPopovers(exceptId = null) {
    for (const id of POPOVER_IDS) {
      if (id === exceptId) continue;
      const el = $(id);
      if (el) el.classList.add('hidden');
    }
    if (exceptId !== 'scope-menu') $('scope-btn')?.setAttribute('aria-expanded', 'false');
    if (exceptId !== 'queue-popover') $('queue-btn')?.setAttribute('aria-expanded', 'false');
    if (exceptId !== 'inflight-popover') $('inflight-btn')?.setAttribute('aria-expanded', 'false');
    if (exceptId !== 'snooze-menu') $('btn-snooze')?.setAttribute('aria-expanded', 'false');
  }

  function hasOpenPopover() {
    return POPOVER_IDS.some((id) => {
      const el = $(id);
      return el && !el.classList.contains('hidden');
    });
  }

  // ---------- Rendering: Topbar & Popovers ----------
  function getScopeDisplayLabel() {
    if (state.scope === 'current' && state.currentLead) return '当前实例';
    if (state.scope === 'lead' && state.selectedLead) return state.selectedLead;
    return '全部实例';
  }

  function renderTopbar() {
    $('scope-label').textContent = getScopeDisplayLabel();

    const { list, index } = getActiveDecision();
    const count = list.length;

    // Sync Antigravity auxiliary pane tab title with pending badge count
    if (isInHost && window.sidecar?.ui?.setTabTitle) {
      window.sidecar.ui.setTabTitle(count > 0 ? `Dev Lead · ${count}` : 'Dev Lead');
    }
    document.title = count > 0 ? `Dev Lead (${count})` : 'Dev Lead';

    // Async in-flight pulse badge
    const inFlightSize = state.inFlight.size;
    const inflightAnchor = $('inflight-anchor');
    if (inFlightSize > 0) {
      inflightAnchor.classList.remove('hidden');
      $('inflight-count').textContent = String(inFlightSize);
    } else {
      inflightAnchor.classList.add('hidden');
      $('inflight-popover').classList.add('hidden');
    }

    // Queue stepper
    const stepper = $('stepper');
    if (count > 0) {
      stepper.classList.remove('hidden');
      $('queue-pos').textContent = `${index + 1} / ${count}`;
      $('btn-prev').disabled = index <= 0;
      $('btn-next').disabled = index >= count - 1;
    } else {
      stepper.classList.add('hidden');
      $('queue-popover').classList.add('hidden');
    }
  }

  function renderScopeMenu() {
    const menu = $('scope-menu');
    menu.textContent = '';

    if (state.currentLead) {
      const currInst = state.instances.find((i) => i.name === state.currentLead);
      const item = document.createElement('button');
      item.type = 'button';
      item.className = `menu-item${state.scope === 'current' ? ' is-active' : ''}`;
      item.setAttribute('role', 'menuitem');
      item.innerHTML = `<span>当前实例（${escHtml(state.currentLead)}）</span><span class="menu-item-meta num">${currInst ? currInst.pendingCount : 0}</span>`;
      item.addEventListener('click', () => {
        state.scope = 'current';
        state.selectedLead = '';
        state.userChoseScope = true;
        persistScopeChoice();
        closeAllPopovers();
        closePreview();
        fetchDecisions();
      });
      menu.appendChild(item);
    }

    const allItem = document.createElement('button');
    allItem.type = 'button';
    allItem.className = `menu-item${state.scope === 'all' ? ' is-active' : ''}`;
    allItem.setAttribute('role', 'menuitem');
    allItem.innerHTML = `<span>全部实例</span><span class="menu-item-meta num">${state.totalPendingAll}</span>`;
    allItem.addEventListener('click', () => {
      state.scope = 'all';
      state.selectedLead = '';
      state.userChoseScope = true;
      persistScopeChoice();
      closeAllPopovers();
      closePreview();
      fetchDecisions();
    });
    menu.appendChild(allItem);

    if (state.instances.length > 1) {
      const div = document.createElement('div');
      div.className = 'menu-divider';
      menu.appendChild(div);

      for (const inst of state.instances) {
        const btn = document.createElement('button');
        btn.type = 'button';
        const isActive = state.scope === 'lead' && state.selectedLead === inst.name;
        btn.className = `menu-item${isActive ? ' is-active' : ''}`;
        btn.setAttribute('role', 'menuitem');
        btn.innerHTML = `<span>${escHtml(inst.name)}</span><span class="menu-item-meta num">${inst.pendingCount}</span>`;
        btn.addEventListener('click', () => {
          state.scope = 'lead';
          state.selectedLead = inst.name;
          state.userChoseScope = true;
          persistScopeChoice();
          closeAllPopovers();
          closePreview();
          fetchDecisions();
        });
        menu.appendChild(btn);
      }
    }

    const divBottom = document.createElement('div');
    divBottom.className = 'menu-divider';
    menu.appendChild(divBottom);

    if (state.snoozedCount > 0) {
      const restoreBtn = document.createElement('button');
      restoreBtn.type = 'button';
      restoreBtn.className = 'menu-item';
      restoreBtn.setAttribute('role', 'menuitem');
      restoreBtn.innerHTML = `<span>恢复稍后处理</span><span class="menu-item-meta num">${state.snoozedCount}</span>`;
      restoreBtn.addEventListener('click', async () => {
        closeAllPopovers();
        await unsnoozeAll();
      });
      menu.appendChild(restoreBtn);
    }

    const copyBtn = document.createElement('button');
    copyBtn.type = 'button';
    copyBtn.className = 'menu-item';
    copyBtn.setAttribute('role', 'menuitem');
    copyBtn.innerHTML = `<span>复制本机 Web 地址</span><span class="menu-item-meta" id="copy-url-status"></span>`;
    copyBtn.addEventListener('click', async () => {
      const targetUrl = state.panelUrl || window.location.href;
      const ok = await copyTextQuietly(targetUrl);
      const status = copyBtn.querySelector('#copy-url-status');
      if (status) status.textContent = ok ? '已复制' : '复制失败';
      setTimeout(() => closeAllPopovers(), 700);
    });
    menu.appendChild(copyBtn);
  }

  function renderQueuePopover() {
    const pop = $('queue-popover');
    pop.textContent = '';

    const { list, item: currentItem } = getActiveDecision();
    const nowMs = Date.now();

    const header = document.createElement('div');
    header.className = 'menu-section-title';
    header.innerHTML = `<span>待你决定</span><span class="num">${list.length}</span>`;
    pop.appendChild(header);

    for (const dec of list) {
      const wait = formatWait(dec.sinceMs, nowMs);
      const row = document.createElement('button');
      row.type = 'button';
      row.className = `queue-row${currentItem && dec.key === currentItem.key ? ' is-current' : ''}`;
      row.setAttribute('role', 'option');
      const dot = wait.isUrgent ? '<span class="urgent-dot" aria-hidden="true"></span>' : '';
      const subParts = [dec.leadName];
      if (dec.issue && dec.issue.id) subParts.push(dec.issue.id);
      row.innerHTML = `
        <div class="queue-row-top">
          <span class="queue-row-title">${dot}<span class="queue-row-title-text">${escHtml(dec.title)}</span></span>
          <span class="queue-row-wait num${wait.isOverdue ? ' is-overdue' : ''}">${escHtml(wait.label)}</span>
        </div>
        <div class="queue-row-sub">${escHtml(subParts.join(' · '))}</div>
      `;
      row.addEventListener('click', () => {
        jumpToDecision(dec.key);
        closeAllPopovers();
      });
      pop.appendChild(row);
    }

    if (state.snoozedItems.length > 0) {
      const div = document.createElement('div');
      div.className = 'menu-divider';
      pop.appendChild(div);

      const sHeader = document.createElement('div');
      sHeader.className = 'menu-section-title';
      sHeader.innerHTML = `<span>稍后处理</span><span class="num">${state.snoozedItems.length}</span>`;
      pop.appendChild(sHeader);

      for (const sItem of state.snoozedItems) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'menu-item';
        btn.innerHTML = `<span class="menu-item-label">${escHtml(sItem.title)}</span><span class="menu-item-meta num">${escHtml(formatClock(sItem.untilMs))}</span>`;
        btn.addEventListener('click', async () => {
          closeAllPopovers();
          await unsnoozeOne(sItem.key);
        });
        pop.appendChild(btn);
      }
    }

    if (state.inFlight.size > 0) {
      const div = document.createElement('div');
      div.className = 'menu-divider';
      pop.appendChild(div);

      const fHeader = document.createElement('div');
      fHeader.className = 'menu-section-title';
      fHeader.innerHTML = `<span>等待大管家确认</span><span class="num">${state.inFlight.size}</span>`;
      pop.appendChild(fHeader);
    }
  }

  function renderInflightPopover() {
    const pop = $('inflight-popover');
    pop.textContent = '';
    const nowMs = Date.now();

    const header = document.createElement('div');
    header.className = 'menu-section-title';
    header.innerHTML = `<span>等待大管家消化</span><span class="num">${state.inFlight.size}</span>`;
    pop.appendChild(header);

    for (const entry of state.inFlight.values()) {
      const elapsed = nowMs - entry.sentAt;
      const isSlow = elapsed >= SLOW_CONFIRM_MS;
      const row = document.createElement('div');
      row.className = 'queue-row';
      row.style.cursor = isSlow && entry.item.owner ? 'pointer' : 'default';
      row.innerHTML = `
        <div class="queue-row-top">
          <span class="queue-row-title"><span class="queue-row-title-text">${escHtml(entry.item.title)}</span></span>
          <span class="queue-row-wait num${isSlow ? ' is-overdue' : ''}">${isSlow ? '确认较慢' : '处理中'}</span>
        </div>
        <div class="queue-row-sub">${escHtml(entry.item.leadName)}${isSlow ? ' · 点击查看原会话' : ''}</div>
      `;
      if (isSlow && entry.item.owner) {
        row.addEventListener('click', () => {
          focusConversation(entry.item);
          closeAllPopovers();
        });
      }
      pop.appendChild(row);
    }
  }

  // ---------- Rendering: Empty State & Decision Letter ----------
  function renderEmptyState() {
    $('triage-view').classList.add('hidden');
    closePreview({ rerender: false });

    const empty = $('empty-state');
    empty.classList.remove('hidden');

    const titleEl = $('empty-title');
    const subEl = $('empty-sub');
    const actionsEl = $('empty-actions');
    subEl.textContent = '';
    subEl.classList.add('hidden');
    actionsEl.textContent = '';
    actionsEl.classList.add('hidden');

    if (state.inFlight.size > 0) {
      titleEl.textContent = '已全部回复';
      subEl.textContent = `正在等待大管家处理 ${state.inFlight.size} 项`;
      subEl.classList.remove('hidden');
    } else if (state.scope === 'current' && state.otherInstancesPendingCount > 0) {
      titleEl.textContent = '当前实例已清零';
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'empty-link';
      btn.textContent = `查看其他 ${state.otherInstancesPendingCount} 项`;
      btn.addEventListener('click', () => {
        state.scope = 'all';
        state.selectedLead = '';
        state.userChoseScope = true;
        persistScopeChoice();
        fetchDecisions();
      });
      actionsEl.appendChild(btn);
      actionsEl.classList.remove('hidden');
    } else {
      titleEl.textContent = '全部清零';
    }

    if (state.snoozedCount > 0) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'empty-link';
      btn.textContent = `${state.snoozedCount} 项稍后处理 · 恢复查看`;
      btn.addEventListener('click', () => unsnoozeAll());
      actionsEl.appendChild(btn);
      actionsEl.classList.remove('hidden');
    }
  }

  function evidenceIconSvg(kind) {
    if (kind === 'video') {
      return '<svg viewBox="0 0 14 14" aria-hidden="true"><path d="M4.2 3L11 7L4.2 11V3Z" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linejoin="round"/></svg>';
    }
    if (kind === 'image') {
      return '<svg viewBox="0 0 14 14" aria-hidden="true"><rect x="2" y="2.5" width="10" height="9" rx="1.4" fill="none" stroke="currentColor" stroke-width="1.3"/><circle cx="5.2" cy="5.5" r="0.9" fill="currentColor"/><path d="M2.6 9.8L5.5 7.1L7.8 9.2L9.4 7.8L11.5 9.8" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"/></svg>';
    }
    if (kind === 'link') {
      return '<svg viewBox="0 0 14 14" aria-hidden="true"><path d="M4.2 9.8L9.8 4.2M5.5 4.2H9.8V8.5" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"/></svg>';
    }
    // report
    return '<svg viewBox="0 0 14 14" aria-hidden="true"><path d="M2.5 3.8H11.5M2.5 7H11.5M2.5 10.2H8.2" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round"/></svg>';
  }

  function renderDecisionLetter(item) {
    $('empty-state').classList.add('hidden');
    $('triage-view').classList.remove('hidden');

    // Meta row
    $('meta-lead').textContent = item.leadName;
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
            openExternalUrl(item.issue.url);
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

    // Title
    $('decision-title').textContent = item.title;

    // Body (3-line default clamp, borderless expand toggle only if overflowing)
    const draft = getDraft(item.key);
    const bodyWrap = $('decision-body-wrap');
    const bodyEl = $('decision-body');
    const expandBtn = $('btn-expand');

    if (item.body && item.body.trim()) {
      bodyWrap.classList.remove('hidden');
      bodyEl.textContent = item.body;
      bodyEl.classList.toggle('is-clamped', !draft.expanded);
      expandBtn.textContent = draft.expanded ? '收起' : '展开';
      expandBtn.classList.add('hidden');

      requestAnimationFrame(() => {
        if (state.activeKey !== item.key) return;
        if (draft.expanded) {
          expandBtn.classList.remove('hidden');
        } else {
          const overflows = bodyEl.scrollHeight > bodyEl.clientHeight + 2;
          expandBtn.classList.toggle('hidden', !overflows);
        }
      });
    } else {
      bodyWrap.classList.add('hidden');
    }

    // Evidences (hidden completely if none)
    const evRow = $('evidence-row');
    evRow.textContent = '';
    if (item.evidences && item.evidences.length > 0) {
      evRow.classList.remove('hidden');
      item.evidences.forEach((ev, idx) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        const isActive =
          state.preview &&
          state.preview.decisionKey === item.key &&
          state.preview.evidenceIndex === idx;
        btn.className = `evidence-link${isActive ? ' is-active' : ''}`;
        btn.innerHTML = `${evidenceIconSvg(ev.kind)}<span>${escHtml(ev.label)}</span>`;
        btn.addEventListener('click', () => openEvidence(item, idx));
        evRow.appendChild(btn);
      });
    } else {
      evRow.classList.add('hidden');
    }

    // Unified Composer
    renderComposer(item);
  }

  function renderWaitTime(item) {
    const waitEl = $('meta-wait');
    const wait = formatWait(item.sinceMs, Date.now(), { verbose: true });
    waitEl.className = `meta-wait num${wait.isOverdue ? ' is-overdue' : ''}`;
    waitEl.innerHTML = `${wait.isUrgent ? '<span class="urgent-dot" aria-hidden="true"></span>' : ''}<span>${escHtml(wait.label)}</span>`;
  }

  function renderComposer(item) {
    const draft = getDraft(item.key);
    const optRow = $('option-row');
    optRow.textContent = '';

    if (item.options && item.options.length > 0) {
      optRow.classList.remove('hidden');
      item.options.forEach((opt, idx) => {
        const selected = draft.selectedOption === opt.label;
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = `option-chip${selected ? ' is-selected' : ''}`;
        btn.setAttribute('aria-pressed', selected ? 'true' : 'false');
        btn.title = idx < 3 ? `快捷键 ${idx + 1}` : '';

        const checkSvg = selected
          ? '<svg class="option-check" viewBox="0 0 12 12" aria-hidden="true"><path d="M2.2 6.4L4.8 9L9.8 3.4" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>'
          : '';
        const recHtml = opt.recommended ? '<span class="option-rec">推荐</span>' : '';
        btn.innerHTML = `${checkSvg}<span>${escHtml(opt.label)}</span>${recHtml}`;

        btn.addEventListener('click', () => toggleOption(item, opt.label, { focusInput: true }));
        optRow.appendChild(btn);
      });
    } else {
      optRow.classList.add('hidden');
    }

    const input = $('composer-input');
    if (input.value !== draft.note) {
      input.value = draft.note;
    }
    input.placeholder = draft.selectedOption ? '补充条件（可选）…' : '写下你的决定…';
    autoGrowTextarea(input);
    updateSendButton(item);
  }

  function autoGrowTextarea(el) {
    el.style.height = 'auto';
    const next = Math.min(92, Math.max(42, el.scrollHeight));
    el.style.height = `${next}px`;
  }

  function updateSendButton(item) {
    const draft = item ? getDraft(item.key) : null;
    const canSend = Boolean(draft && (draft.selectedOption || draft.note.trim()));
    $('btn-send').disabled = !canSend;
  }

  function toggleOption(item, optionLabel, { focusInput = false } = {}) {
    const draft = getDraft(item.key);
    draft.selectedOption = draft.selectedOption === optionLabel ? '' : optionLabel;
    renderComposer(item);
    if (focusInput) {
      $('composer-input').focus();
    }
  }

  // ---------- Quick Look Evidence Viewer (Wide Split + Narrow Pinned Overlay) ----------
  function saveCurrentPreviewPosition() {
    if (!state.preview) return;
    const container = WIDE_MQ.matches ? $('wide-ql-body') : $('narrow-ql-body');
    const url = state.preview.fileUrl;
    if (!container || !url) return;
    const video = container.querySelector('video');
    if (video && Number.isFinite(video.currentTime)) {
      state.videoTimes.set(url, video.currentTime);
    } else if (state.preview.evidence.kind === 'report') {
      state.reportScrolls.set(url, container.scrollTop);
    }
  }

  function closePreview({ rerender = true } = {}) {
    saveCurrentPreviewPosition();
    if (!state.preview) return;
    state.preview = null;
    $('wide-quicklook').classList.add('hidden');
    $('narrow-quicklook').classList.add('hidden');
    $('workspace').classList.remove('has-wide-preview');
    $('triage-view').classList.remove('has-narrow-preview');
    $('wide-ql-body').textContent = '';
    $('narrow-ql-body').textContent = '';
    if (rerender) {
      const { item } = getActiveDecision();
      if (item) {
        renderDecisionLetter(item);
        const scroller = $('letter-scroll');
        if (scroller && state.letterScrollTop > 0) {
          scroller.scrollTop = state.letterScrollTop;
        }
      }
    }
  }

  async function openEvidence(item, idx) {
    const ev = item.evidences[idx];
    if (!ev) return;

    if (ev.kind === 'link' && ev.url) {
      openExternalUrl(ev.url);
      return;
    }

    // Toggle off if clicking the already open evidence
    if (state.preview && state.preview.decisionKey === item.key && state.preview.evidenceIndex === idx) {
      closePreview();
      return;
    }

    // On narrow AGY sidebar (< 780px), prefer host toggleAuxPane for local Markdown reports
    if (!WIDE_MQ.matches && ev.kind === 'report' && isInHost && window.sidecar?.ui?.toggleAuxPane && ev.fileUri) {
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
    const fileUrl = buildFileUrl(item.leadName, rawPath);
    state.preview = {
      decisionKey: item.key,
      decisionTitle: item.title,
      evidenceIndex: idx,
      evidence: ev,
      fileUrl,
    };

    renderPreview();
    renderDecisionLetter(item);
  }

  async function renderPreview() {
    const prev = state.preview;
    if (!prev) return;

    const isWide = WIDE_MQ.matches;
    const widePane = $('wide-quicklook');
    const narrowPane = $('narrow-quicklook');
    const workspace = $('workspace');
    const triage = $('triage-view');

    if (isWide) {
      narrowPane.classList.add('hidden');
      triage.classList.remove('has-narrow-preview');
      widePane.classList.remove('hidden');
      workspace.classList.add('has-wide-preview');
    } else {
      widePane.classList.add('hidden');
      workspace.classList.remove('has-wide-preview');
      narrowPane.classList.remove('hidden');
      triage.classList.add('has-narrow-preview');
    }

    const labelEl = isWide ? $('wide-ql-label') : $('narrow-ql-label');
    const controlsEl = isWide ? $('wide-ql-controls') : $('narrow-ql-controls');
    const bodyEl = isWide ? $('wide-ql-body') : $('narrow-ql-body');

    if (!isWide) {
      const decTitleEl = $('narrow-ql-decision');
      if (decTitleEl) decTitleEl.textContent = prev.decisionTitle || '';
    }
    labelEl.textContent = prev.evidence.label;
    controlsEl.textContent = '';
    bodyEl.textContent = '';
    bodyEl.className = 'ql-body';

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

      // Speed selector (1x / 1.5x / 2x)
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
      const res = await sidecarFetch(prev.fileUrl, { method: 'GET' });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const text = await res.text();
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

  WIDE_MQ.addEventListener('change', () => {
    if (state.preview) renderPreview();
  });

  // ---------- Decision Sending + 5s Real Undo ----------
  function animateQueueStep(fn) {
    const triage = $('triage-view');
    triage.classList.add('is-transitioning');
    setTimeout(() => {
      fn();
      requestAnimationFrame(() => triage.classList.remove('is-transitioning'));
    }, 150);
  }

  function submitCurrentDecision() {
    const { list, index, item } = getActiveDecision();
    if (!item) return;

    const draft = getDraft(item.key);
    const selectedOption = draft.selectedOption.trim();
    const note = draft.note.trim();
    if (!selectedOption && !note) return;

    closeAllPopovers();
    if (state.preview && state.preview.decisionKey === item.key) {
      closePreview({ rerender: false });
    }
    hideErrorToast();

    // Determine next active item before hiding current one
    const nextItem = list[index + 1] || list[index - 1] || null;
    const entry = {
      key: item.key,
      item,
      selectedOption,
      note,
      expiresAt: Date.now() + UNDO_WINDOW_MS,
      timerId: null,
    };

    entry.timerId = setTimeout(() => {
      commitDecision(entry);
    }, UNDO_WINDOW_MS);

    state.pendingUndos.push(entry);
    state.drafts.delete(item.key);

    animateQueueStep(() => {
      state.activeKey = nextItem ? nextItem.key : null;
      renderAll();
    });
  }

  function undoLatestDecision() {
    if (state.pendingUndos.length === 0) return;
    const entry = state.pendingUndos.pop();
    clearTimeout(entry.timerId);

    // Restore original selection & note draft and jump directly back
    state.drafts.set(entry.key, {
      selectedOption: entry.selectedOption,
      note: entry.note,
      expanded: false,
    });
    state.activeKey = entry.key;
    renderAll();
  }

  async function commitDecision(entry) {
    const idx = state.pendingUndos.indexOf(entry);
    if (idx !== -1) state.pendingUndos.splice(idx, 1);

    state.inFlight.set(entry.key, {
      key: entry.key,
      item: entry.item,
      selectedOption: entry.selectedOption,
      note: entry.note,
      sentAt: Date.now(),
    });
    renderTopbar();
    renderUndoBar();
    if (!getActiveDecision().item) {
      renderEmptyState();
    }

    try {
      const res = await sidecarFetch('/api/decide', {
        method: 'POST',
        body: JSON.stringify({
          leadName: entry.item.leadName,
          decisionId: entry.item.decisionId,
          title: entry.item.title,
          selectedOption: entry.selectedOption,
          note: entry.note,
          conversationId: entry.item.owner || getConvId(),
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        if (res.status === 409 && data.duplicate) {
          return;
        }
        throw new Error(data.error || `HTTP ${res.status}`);
      }
      // Keep in inFlight until SSE removes it from state.md; refresh once shortly after
      setTimeout(() => fetchDecisions({ silent: true }), 1200);
    } catch (err) {
      // Delivery failed: restore item & full draft back into queue + show retry error bar!
      state.inFlight.delete(entry.key);
      state.drafts.set(entry.key, {
        selectedOption: entry.selectedOption,
        note: entry.note,
        expanded: false,
      });
      state.activeKey = entry.key;
      showErrorToast(
        `发送失败（${entry.item.title}）：${err.message || err}`,
        entry,
      );
      renderAll();
    }
  }

  function renderUndoBar() {
    const bar = $('undo-bar');
    if (state.pendingUndos.length === 0) {
      bar.classList.add('hidden');
      return;
    }
    const latest = state.pendingUndos[state.pendingUndos.length - 1];
    const secs = Math.max(1, Math.ceil((latest.expiresAt - Date.now()) / 1000));
    const text =
      state.pendingUndos.length === 1
        ? '上一项已确认'
        : `已确认 ${state.pendingUndos.length} 项`;
    $('undo-text').textContent = text;
    $('undo-countdown').textContent = `${secs}s`;
    bar.classList.remove('hidden');
  }

  function showErrorToast(message, retryEntry) {
    state.lastError = { message, retryEntry };
    $('error-text').textContent = message;
    $('btn-retry').classList.toggle('hidden', !retryEntry);
    $('error-bar').classList.remove('hidden');
  }

  function hideErrorToast() {
    state.lastError = null;
    $('error-bar').classList.add('hidden');
  }

  // ---------- Snooze / Unsnooze ----------
  async function snoozeCurrent(duration) {
    const { list, index, item } = getActiveDecision();
    if (!item) return;
    closeAllPopovers();

    const nextItem = list[index + 1] || list[index - 1] || null;
    try {
      const res = await sidecarFetch('/api/snooze', {
        method: 'POST',
        body: JSON.stringify({
          leadName: item.leadName,
          decisionId: item.decisionId,
          key: item.key,
          duration,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) {
        throw new Error(data.error || `HTTP ${res.status}`);
      }
      if (state.preview && state.preview.decisionKey === item.key) {
        closePreview({ rerender: false });
      }
      animateQueueStep(() => {
        state.activeKey = nextItem ? nextItem.key : null;
        fetchDecisions({ silent: true });
      });
    } catch (err) {
      showErrorToast(`延后失败：${err.message || err}`, null);
    }
  }

  async function unsnoozeAll() {
    try {
      const firstRestoredKey = state.snoozedItems.length > 0 ? state.snoozedItems[0].key : null;
      const body = { all: true };
      if (state.scope === 'current' && state.currentLead) body.leadName = state.currentLead;
      if (state.scope === 'lead' && state.selectedLead) body.leadName = state.selectedLead;
      await sidecarFetch('/api/unsnooze', {
        method: 'POST',
        body: JSON.stringify(body),
      });
      if (firstRestoredKey) state.activeKey = firstRestoredKey;
      await fetchDecisions({ silent: true });
    } catch (err) {
      showErrorToast(`恢复失败：${err.message || err}`, null);
    }
  }

  async function unsnoozeOne(key) {
    try {
      await sidecarFetch('/api/unsnooze', {
        method: 'POST',
        body: JSON.stringify({ key }),
      });
      state.activeKey = key;
      await fetchDecisions({ silent: true });
    } catch (err) {
      showErrorToast(`恢复失败：${err.message || err}`, null);
    }
  }

  // ---------- Follow-up Navigation (Never mutates clipboard) ----------
  function focusConversation(item) {
    if (!item) return;
    if (isInHost && window.sidecar?.ui?.toggleConversation && item.owner) {
      window.sidecar.ui.toggleConversation(item.owner);
      return;
    }

    const hint = $('followup-hint');
    const ownerShort = item.owner ? item.owner.slice(0, 8) : '未绑定会话';
    hint.innerHTML = `请在 Antigravity 中切换至大管家实例 <strong>${escHtml(item.leadName)}</strong>（会话 <code>${escHtml(ownerShort)}</code>）继续追问「${escHtml(item.title)}」。`;
    closeAllPopovers('followup-hint');
    hint.classList.remove('hidden');
  }

  async function copyTextQuietly(text) {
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

  // ---------- Navigation ----------
  function jumpToDecision(key) {
    if (!key || key === state.activeKey) return;
    if (state.preview && state.preview.decisionKey !== key) {
      closePreview({ rerender: false });
    }
    state.activeKey = key;
    renderAll();
  }

  function stepDecision(delta) {
    const { list, index } = getActiveDecision();
    if (list.length <= 1) return;
    const nextIdx = index + delta;
    if (nextIdx < 0 || nextIdx >= list.length) return;
    jumpToDecision(list[nextIdx].key);
  }

  // ---------- Master Render ----------
  function renderAll() {
    renderTopbar();
    renderUndoBar();

    const { item } = getActiveDecision();
    if (!item) {
      renderEmptyState();
      return;
    }
    // Keep preview consistent with active item
    if (state.preview && state.preview.decisionKey !== item.key) {
      closePreview({ rerender: false });
    }
    renderDecisionLetter(item);
  }

  // ---------- Event Wiring ----------
  $('scope-btn').addEventListener('click', (e) => {
    e.stopPropagation();
    const menu = $('scope-menu');
    const willOpen = menu.classList.contains('hidden');
    closeAllPopovers();
    if (willOpen) {
      renderScopeMenu();
      menu.classList.remove('hidden');
      $('scope-btn').setAttribute('aria-expanded', 'true');
    }
  });

  $('queue-btn').addEventListener('click', (e) => {
    e.stopPropagation();
    const pop = $('queue-popover');
    const willOpen = pop.classList.contains('hidden');
    closeAllPopovers();
    if (willOpen) {
      renderQueuePopover();
      pop.classList.remove('hidden');
      $('queue-btn').setAttribute('aria-expanded', 'true');
    }
  });

  $('inflight-btn').addEventListener('click', (e) => {
    e.stopPropagation();
    const pop = $('inflight-popover');
    const willOpen = pop.classList.contains('hidden');
    closeAllPopovers();
    if (willOpen) {
      renderInflightPopover();
      pop.classList.remove('hidden');
      $('inflight-btn').setAttribute('aria-expanded', 'true');
    }
  });

  $('btn-prev').addEventListener('click', () => stepDecision(-1));
  $('btn-next').addEventListener('click', () => stepDecision(1));

  $('btn-expand').addEventListener('click', () => {
    const { item } = getActiveDecision();
    if (!item) return;
    const draft = getDraft(item.key);
    draft.expanded = !draft.expanded;
    renderDecisionLetter(item);
  });

  $('wide-ql-close').addEventListener('click', () => closePreview());
  $('narrow-ql-close').addEventListener('click', () => closePreview());

  const composerInput = $('composer-input');
  composerInput.addEventListener('compositionstart', () => {
    state.isComposing = true;
  });
  composerInput.addEventListener('compositionend', () => {
    state.isComposing = false;
  });
  composerInput.addEventListener('input', () => {
    const { item } = getActiveDecision();
    if (!item) return;
    const draft = getDraft(item.key);
    draft.note = composerInput.value;
    autoGrowTextarea(composerInput);
    updateSendButton(item);
  });
  composerInput.addEventListener('keydown', (e) => {
    // Image gallery arrow navigation inside Quick Look
    if (!isEditableFocus() && state.preview && state.preview.evidence.kind === 'image') {
      if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
        const { item } = getActiveDecision();
        if (item) {
          const imgIndices = item.evidences
            .map((ev, i) => (ev.kind === 'image' ? i : -1))
            .filter((i) => i !== -1);
          if (imgIndices.length > 1) {
            const pos = imgIndices.indexOf(state.preview.evidenceIndex);
            const nextPos = e.key === 'ArrowRight'
              ? (pos + 1) % imgIndices.length
              : (pos - 1 + imgIndices.length) % imgIndices.length;
            e.preventDefault();
            openEvidence(item, imgIndices[nextPos]);
            return;
          }
        }
      }
    }

    if (e.key === 'Escape') {
      if (state.preview) {
        e.preventDefault();
        closePreview();
      } else if (hasOpenPopover()) {
        e.preventDefault();
        closeAllPopovers();
      } else {
        composerInput.blur();
      }
      return;
    }
    if (e.key === 'Enter' && !e.shiftKey) {
      // Strictly guard Chinese / Japanese IME composition
      if (state.isComposing || e.isComposing || e.keyCode === 229) return;
      const { item } = getActiveDecision();
      if (!item) return;
      const draft = getDraft(item.key);
      if (draft.selectedOption || draft.note.trim()) {
        e.preventDefault();
        submitCurrentDecision();
      }
    }
  });

  $('btn-send').addEventListener('click', submitCurrentDecision);
  $('btn-undo').addEventListener('click', undoLatestDecision);

  $('btn-retry').addEventListener('click', () => {
    if (!state.lastError || !state.lastError.retryEntry) return;
    const prevEntry = state.lastError.retryEntry;
    const latestDraft = state.drafts.get(prevEntry.key);
    const entry = {
      ...prevEntry,
      selectedOption: latestDraft ? latestDraft.selectedOption.trim() : prevEntry.selectedOption,
      note: latestDraft ? latestDraft.note.trim() : prevEntry.note,
    };
    hideErrorToast();
    state.drafts.delete(entry.key);
    commitDecision(entry);
  });
  $('btn-error-close').addEventListener('click', hideErrorToast);

  $('btn-followup').addEventListener('click', (e) => {
    e.stopPropagation();
    const { item } = getActiveDecision();
    if (item) focusConversation(item);
  });

  $('btn-snooze').addEventListener('click', (e) => {
    e.stopPropagation();
    const menu = $('snooze-menu');
    const willOpen = menu.classList.contains('hidden');
    closeAllPopovers();
    if (willOpen) {
      menu.classList.remove('hidden');
      $('btn-snooze').setAttribute('aria-expanded', 'true');
    }
  });

  $('snooze-menu').addEventListener('click', (e) => {
    const target = e.target.closest('[data-snooze]');
    if (!target) return;
    snoozeCurrent(target.getAttribute('data-snooze'));
  });

  document.addEventListener('click', (e) => {
    if (!e.target.closest('.menu-anchor')) {
      closeAllPopovers();
    }
  });

  // ---------- Global Keyboard Flow (Non-Input Focus) ----------
  function isEditableFocus() {
    const el = document.activeElement;
    if (!el) return false;
    const tag = el.tagName;
    return tag === 'TEXTAREA' || tag === 'INPUT' || tag === 'SELECT' || el.isContentEditable;
  }

  document.addEventListener('keydown', (e) => {
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    if (state.isComposing || e.isComposing || e.keyCode === 229) return;

    // Video playback controls inside Quick Look when not typing
    if (!isEditableFocus() && state.preview && state.preview.evidence.kind === 'video') {
      const container = WIDE_MQ.matches ? $('wide-ql-body') : $('narrow-ql-body');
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

    // Image gallery arrow navigation inside Quick Look
    if (!isEditableFocus() && state.preview && state.preview.evidence.kind === 'image') {
      if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
        const { item } = getActiveDecision();
        if (item) {
          const imgIndices = item.evidences
            .map((ev, i) => (ev.kind === 'image' ? i : -1))
            .filter((i) => i !== -1);
          if (imgIndices.length > 1) {
            const pos = imgIndices.indexOf(state.preview.evidenceIndex);
            const nextPos = e.key === 'ArrowRight'
              ? (pos + 1) % imgIndices.length
              : (pos - 1 + imgIndices.length) % imgIndices.length;
            e.preventDefault();
            openEvidence(item, imgIndices[nextPos]);
            return;
          }
        }
      }
    }

    if (e.key === 'Escape') {
      if (hasOpenPopover()) {
        e.preventDefault();
        closeAllPopovers();
      } else if (state.preview) {
        e.preventDefault();
        closePreview();
      }
      return;
    }

    if (isEditableFocus()) return;

    const key = e.key.toLowerCase();
    const { item } = getActiveDecision();

    if (key === 'z') {
      if (state.pendingUndos.length > 0) {
        e.preventDefault();
        undoLatestDecision();
      }
      return;
    }

    if (!item) return;

    if (key === 'j') {
      e.preventDefault();
      stepDecision(1);
    } else if (key === 'k') {
      e.preventDefault();
      stepDecision(-1);
    } else if (key === '1' || key === '2' || key === '3') {
      const idx = Number(key) - 1;
      if (item.options && item.options[idx]) {
        e.preventDefault();
        toggleOption(item, item.options[idx].label, { focusInput: false });
      }
    } else if (e.key === 'Enter') {
      const draft = getDraft(item.key);
      if (draft.selectedOption || draft.note.trim()) {
        e.preventDefault();
        submitCurrentDecision();
      }
    } else if (key === 'e') {
      const reportIdx = item.evidences.findIndex((ev) => ev.kind === 'report');
      const targetIdx = reportIdx !== -1 ? reportIdx : item.evidences.length > 0 ? 0 : -1;
      if (targetIdx !== -1) {
        e.preventDefault();
        openEvidence(item, targetIdx);
      }
    } else if (key === 'r') {
      const videoIdx = item.evidences.findIndex((ev) => ev.kind === 'video');
      const fallbackIdx = videoIdx !== -1 ? videoIdx : item.evidences.findIndex((ev) => ev.kind === 'image');
      if (fallbackIdx !== -1) {
        e.preventDefault();
        openEvidence(item, fallbackIdx);
      }
    }
  });

  // ---------- Timers (Undo 1s tick, Wait-time 30s tick, Snooze expiry / fallback sync) ----------
  setInterval(() => {
    if (state.pendingUndos.length > 0) {
      renderUndoBar();
    }
  }, 250);

  setInterval(() => {
    const { item } = getActiveDecision();
    if (item && !$('triage-view').classList.contains('hidden')) {
      renderWaitTime(item);
    }
    if (state.nextSnoozeUntilMs && Date.now() >= state.nextSnoozeUntilMs) {
      fetchDecisions({ silent: true });
    }
  }, 15_000);

  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) {
      fetchDecisions({ silent: true });
    }
  });

  // ---------- Boot ----------
  fetchDecisions();
})();
