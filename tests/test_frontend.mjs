/**
 * Pure Node unit tests for frontend layered client modules:
 *   - client/format.js (XSS-safe Markdown renderer, wait-time & clock formatting)
 *   - client/store.js  (host vs standalone scope isolation, undo state machine,
 *                       transition guard, persisted in-flight reconciliation, report cache)
 */

import assert from 'node:assert/strict';
import { describe, test } from 'node:test';

import {
  escHtml,
  formatAuditEvent,
  formatClock,
  formatElapsedCompact,
  formatHarnessBadge,
  formatHealthBadge,
  formatRelativeTime,
  formatUndoSummary,
  formatUpdateMenuDescriptor,
  formatWait,
  renderSafeMarkdown,
} from '../plugins/dev-lead-panel/sidecars/panel/client/format.js';
import { findPreviewableEvidenceIndex } from '../plugins/dev-lead-panel/sidecars/panel/client/quicklook.js';
import {
  MOBILE_BREAKPOINT_PX,
  collectMobileFourZones,
  extractMobileBriefLines,
  findRecommendedOption,
  formatDeliveryStateMeta,
  formatVerificationBadge,
  resolveLayoutMode,
  submitWithIdempotentRetry,
} from '../plugins/dev-lead-panel/sidecars/panel/client/render-mobile.js';
import {
  UNKNOWN_KIND_FALLBACK_NOTE,
  getDecisionMetaCards,
  normalizePluginSlots,
  renderDecisionMetaRowsHtml,
  renderDrawerTabsHtml,
  renderOverviewPluginCardsHtml,
  renderPluginCardHtml,
  renderTopbarBadgesHtml,
  sanitizePluginUrl,
} from '../plugins/dev-lead-panel/sidecars/panel/client/render-plugin-slots.js';
import {
  createPanelStore,
  createScopeStorage,
  createThemeStorage,
  cycleThemePreference,
  formatThemePreferenceLabel,
  normalizeThemePreference,
  parseThemeQueryParam,
  resolveEffectiveTheme,
} from '../plugins/dev-lead-panel/sidecars/panel/client/store.js';

function createMemoryStorage() {
  const map = new Map();
  return {
    getItem(k) {
      return map.has(k) ? map.get(k) : null;
    },
    setItem(k, v) {
      map.set(k, String(v));
    },
    clear() {
      map.clear();
    },
  };
}

describe('client/format.js — XSS-safe Markdown & time formatters', () => {
  test('neutralizes raw HTML, script tags, and javascript:/data: links while rendering valid Markdown', () => {
    const md = [
      '# 根因分析 <script>alert(1)</script>',
      '',
      '点击 [安全链接](https://example.com/issue/42) 与 [恶意脚本](javascript:alert(1)) 及 [数据链接](data:text/html,boom)。',
      '',
      '<img src=x onerror=alert(2)>',
      '',
      '| 模块 | 状态 |',
      '| --- | --- |',
      '| `auth` | **通过** |',
      '',
      '```js',
      'const a = "<tag>";',
      '```',
    ].join('\n');

    const html = renderSafeMarkdown(md);
    assert.ok(!html.includes('<script>'));
    assert.ok(!html.includes('<img '));
    assert.ok(!html.includes('href="javascript:'));
    assert.ok(!html.includes('href="data:'));
    assert.ok(html.includes('&lt;script&gt;alert(1)&lt;/script&gt;'));
    assert.ok(html.includes('<a href="https://example.com/issue/42" target="_blank" rel="noopener noreferrer">安全链接</a>'));
    assert.ok(html.includes('<table><thead><tr><th>模块</th><th>状态</th></tr></thead>'));
    assert.ok(html.includes('<code>auth</code>'));
    assert.ok(html.includes('<strong>通过</strong>'));
    assert.ok(html.includes('<pre><code>const a = &quot;&lt;tag&gt;&quot;;</code></pre>'));
  });

  test('formatWait, formatClock, and formatRelativeTime classify thresholds accurately', () => {
    const now = new Date(2026, 11, 24, 15, 0, 0, 0).getTime();
    assert.deepEqual(formatWait(now - 20_000, now), { label: '刚刚', isOverdue: false, isUrgent: false });
    assert.deepEqual(formatWait(now - 35 * 60_000, now), { label: '35min', isOverdue: true, isUrgent: false });
    assert.deepEqual(formatWait(now - 150 * 60_000, now, { verbose: true }), {
      label: '已等待 2h30m',
      isOverdue: true,
      isUrgent: true,
    });
    assert.equal(formatClock(new Date(2026, 11, 24, 16, 5, 0, 0).getTime(), now), '16:05');
    assert.equal(formatClock(new Date(2026, 11, 25, 9, 0, 0, 0).getTime(), now), '明天 09:00');
    assert.equal(formatRelativeTime(now - 20_000, now), '刚刚');
    assert.equal(formatRelativeTime(now - 12 * 60_000, now), '12min 前');
    assert.equal(formatRelativeTime(now - 3 * 3600_000, now), '3h 前');
    assert.equal(formatRelativeTime(now - 50 * 3600_000, now), '2d 前');
    assert.equal(formatRelativeTime(null, now), '');
    assert.equal(escHtml(`&<>"'`), '&amp;&lt;&gt;&quot;&#39;');
  });
});

describe('client/store.js — scope isolation, undo state machine, overview mode, and in-flight sync', () => {
  test('isolates host sidebar scope (per conversationId sessionStorage) from standalone browser (localStorage)', () => {
    const local = createMemoryStorage();
    const session = createMemoryStorage();

    // Standalone browser saves scope='all'
    const standaloneStorage = createScopeStorage({ isInHost: false, localStorageRef: local, sessionStorageRef: session });
    const standaloneStore = createPanelStore({ isInHost: false, scopeStorage: standaloneStorage });
    standaloneStore.setScope('all');

    // Host sidebar for conv-A starts fresh ('auto' -> resolves to 'current' when bound!)
    const hostStorageA = createScopeStorage({
      isInHost: true,
      conversationId: 'conv-A',
      localStorageRef: local,
      sessionStorageRef: session,
    });
    const hostStoreA = createPanelStore({ isInHost: true, scopeStorage: hostStorageA });
    assert.equal(hostStoreA.state.scope, 'auto');
    hostStoreA.applyServerDecisions({
      currentLead: 'frontend',
      instances: [{ name: 'frontend', pendingCount: 1 }],
      decisions: [],
      inFlightItems: [],
    });
    assert.equal(hostStoreA.state.scope, 'current');

    // Switching host sidebar for conv-A to 'all' does NOT affect host sidebar for conv-B
    hostStoreA.setScope('all');
    const hostStorageB = createScopeStorage({
      isInHost: true,
      conversationId: 'conv-B',
      localStorageRef: local,
      sessionStorageRef: session,
    });
    const hostStoreB = createPanelStore({ isInHost: true, scopeStorage: hostStorageB });
    assert.equal(hostStoreB.state.scope, 'auto');
  });

  test('guards against double submission during transition and supports undo, commit, failure rollback, and cache invalidation', () => {
    const store = createPanelStore({ isInHost: false });
    const item1 = { key: 'fe::P1', leadName: 'fe', decisionId: 'P1', title: '问题 1', owner: 'conv-1' };
    const item2 = { key: 'fe::P2', leadName: 'fe', decisionId: 'P2', title: '问题 2', owner: 'conv-1' };

    store.applyServerDecisions({
      currentLead: null,
      instances: [{ name: 'fe', pendingCount: 2 }],
      decisions: [item1, item2],
      inFlightItems: [],
    });

    // Blocked while transition animation is running
    store.state.isTransitioning = true;
    assert.equal(store.enqueuePendingUndo(item1, { selectedOption: 'A', note: '' }), null);
    store.state.isTransitioning = false;

    // Enqueue succeeds and blocks duplicate enqueue for same key
    const queued = store.enqueuePendingUndo(item1, { selectedOption: '方案 A', note: '先补单测', nowMs: 1000 });
    assert.ok(queued);
    assert.equal(queued.nextActiveKey, 'fe::P2');
    assert.equal(store.enqueuePendingUndo(item1, { selectedOption: '方案 A', note: '' }), null);
    assert.deepEqual(store.getVisibleDecisions().map((d) => d.key), ['fe::P2']);

    // Undo restores draft & activeKey
    const popped = store.popLatestPendingUndo();
    assert.equal(popped.key, 'fe::P1');
    assert.equal(store.state.activeKey, 'fe::P1');
    assert.equal(store.getDraft('fe::P1').selectedOption, '方案 A');
    assert.equal(store.getDraft('fe::P1').note, '先补单测');

    // Re-enqueue -> commit -> rollback on error
    const queued2 = store.enqueuePendingUndo(item1, { selectedOption: '方案 A', note: '补充' });
    store.beginCommitUndo(queued2.entry, 2000);
    assert.equal(store.state.pendingUndos.length, 0);
    assert.equal(store.getCombinedInFlight().length, 1);

    store.rollbackCommitFailure(queued2.entry, '502 network error');
    assert.equal(store.getCombinedInFlight().length, 0);
    assert.equal(store.state.activeKey, 'fe::P1');
    assert.equal(store.getDraft('fe::P1').note, '补充');
    assert.equal(store.state.lastError.message, '502 network error');

    // Persisted serverInFlight merges cleanly and reconciles localInFlight
    store.beginCommitUndo(queued2.entry, 3000);
    store.applyServerDecisions({
      currentLead: null,
      instances: [{ name: 'fe', pendingCount: 1 }],
      decisions: [item2],
      inFlightItems: [
        { key: 'fe::P1', leadName: 'fe', decisionId: 'P1', title: '问题 1', owner: 'conv-1', sentAtMs: 3005 },
      ],
    });
    assert.equal(store.state.localInFlight.size, 0);
    assert.equal(store.getCombinedInFlight().length, 1);
    assert.equal(store.getCombinedInFlight()[0].persisted, true);

    // Report cache invalidation
    store.state.reportCache.set('/api/file?lead=fe&path=reports/T1.md', '# old');
    store.invalidateReportCache();
    assert.equal(store.state.reportCache.size, 0);
  });

  test('manages viewMode, applyServerOverview, inProgress counters, and toggleSummaryExpanded', () => {
    const store = createPanelStore({ isInHost: false });
    assert.equal(store.state.viewMode, 'triage');
    assert.equal(store.state.overviewData, null);
    assert.equal(store.state.totalInProgress, 0);
    assert.equal(store.state.totalInProgressAll, 0);
    assert.ok(store.state.expandedSummaries instanceof Set);

    // Decisions payload hydrates inProgress counters before overview is ever opened
    store.applyServerDecisions({
      currentLead: 'fe',
      instances: [{ name: 'fe', pendingCount: 0, inProgressCount: 2, monitorCount: 1 }],
      decisions: [],
      inFlightItems: [],
      totalInProgress: 2,
      totalInProgressAll: 5,
    });
    assert.equal(store.state.totalInProgress, 2);
    assert.equal(store.state.totalInProgressAll, 5);

    // setViewMode switches cleanly and normalizes unknown values to 'triage'
    assert.equal(store.setViewMode('overview'), 'overview');
    assert.equal(store.state.viewMode, 'overview');
    assert.equal(store.setViewMode('invalid-mode'), 'triage');
    assert.equal(store.state.viewMode, 'triage');

    // applyServerOverview stores payload and updates counters
    const overviewPayload = {
      ok: true,
      scope: 'all',
      currentLead: 'fe',
      instances: [{ name: 'fe', inProgress: [{ taskId: 'T1', title: '构建' }], monitors: [] }],
      totalInProgress: 3,
      totalInProgressAll: 4,
      totalMonitors: 1,
      totalMonitorsAll: 1,
    };
    store.applyServerOverview(overviewPayload);
    assert.equal(store.state.overviewData, overviewPayload);
    assert.equal(store.state.totalInProgress, 3);
    assert.equal(store.state.totalInProgressAll, 4);

    // toggleSummaryExpanded toggles Set membership cleanly
    assert.equal(store.toggleSummaryExpanded('fe::T1-1.summary.md'), true);
    assert.equal(store.state.expandedSummaries.has('fe::T1-1.summary.md'), true);
    assert.equal(store.toggleSummaryExpanded('fe::T1-1.summary.md'), false);
    assert.equal(store.state.expandedSummaries.has('fe::T1-1.summary.md'), false);
    assert.equal(store.toggleSummaryExpanded(''), false);
  });

  test('resolves standalone theme (?theme= > localStorage > system), cycles modes, and keeps host 100% host-driven', () => {
    assert.equal(normalizeThemePreference('DARK'), 'dark');
    assert.equal(normalizeThemePreference('light'), 'light');
    assert.equal(normalizeThemePreference('auto'), 'system');
    assert.equal(normalizeThemePreference('unknown'), 'system');

    assert.equal(parseThemeQueryParam('?theme=dark'), 'dark');
    assert.equal(parseThemeQueryParam('?foo=1&theme=LIGHT'), 'light');
    assert.equal(parseThemeQueryParam('theme=auto'), 'system');
    assert.equal(parseThemeQueryParam('?theme=invalid'), null);
    assert.equal(parseThemeQueryParam(''), null);

    // Cycle order: system -> dark -> light -> system
    assert.equal(cycleThemePreference('system'), 'dark');
    assert.equal(cycleThemePreference('dark'), 'light');
    assert.equal(cycleThemePreference('light'), 'system');
    assert.equal(formatThemePreferenceLabel('system'), '跟随系统');
    assert.equal(formatThemePreferenceLabel('dark'), '深色');
    assert.equal(formatThemePreferenceLabel('light'), '浅色');

    // Storage persists in standalone mode and is strictly a no-op inside host iframe
    const local = createMemoryStorage();
    const standaloneThemeStorage = createThemeStorage({ isInHost: false, localStorageRef: local });
    assert.equal(standaloneThemeStorage.load(), 'system');
    standaloneThemeStorage.save('dark');
    assert.equal(standaloneThemeStorage.load(), 'dark');

    const hostThemeStorage = createThemeStorage({ isInHost: true, localStorageRef: local });
    assert.equal(hostThemeStorage.load(), 'system');
    hostThemeStorage.save('light');
    assert.equal(standaloneThemeStorage.load(), 'dark');

    // Host mode 100% follows Antigravity host luminance/system, ignoring standalone overrides
    assert.equal(
      resolveEffectiveTheme({
        isInHost: true,
        hostBgLuminance: 0.12,
        queryTheme: 'light',
        storedPreference: 'light',
        systemPrefersLight: true,
      }),
      'dark',
    );
    assert.equal(
      resolveEffectiveTheme({
        isInHost: true,
        hostBgLuminance: 0.92,
        queryTheme: 'dark',
        storedPreference: 'dark',
        systemPrefersLight: false,
      }),
      'light',
    );
    assert.equal(
      resolveEffectiveTheme({
        isInHost: true,
        hostBgLuminance: null,
        queryTheme: 'dark',
        storedPreference: 'dark',
        systemPrefersLight: true,
      }),
      'light',
    );

    // Standalone mode priority: ?theme= > storedPreference > system
    assert.equal(
      resolveEffectiveTheme({
        isInHost: false,
        queryTheme: 'dark',
        storedPreference: 'light',
        systemPrefersLight: true,
      }),
      'dark',
    );
    assert.equal(
      resolveEffectiveTheme({
        isInHost: false,
        queryTheme: 'light',
        storedPreference: 'dark',
        systemPrefersLight: false,
      }),
      'light',
    );
    assert.equal(
      resolveEffectiveTheme({
        isInHost: false,
        queryTheme: 'system',
        storedPreference: 'dark',
        systemPrefersLight: true,
      }),
      'light',
    );
    assert.equal(
      resolveEffectiveTheme({
        isInHost: false,
        queryTheme: null,
        storedPreference: 'light',
        systemPrefersLight: false,
      }),
      'light',
    );
    assert.equal(
      resolveEffectiveTheme({
        isInHost: false,
        queryTheme: null,
        storedPreference: 'system',
        systemPrefersLight: false,
      }),
      'dark',
    );
    assert.equal(
      resolveEffectiveTheme({
        isInHost: false,
        queryTheme: null,
        storedPreference: 'system',
        systemPrefersLight: true,
      }),
      'light',
    );
  });

  test('manages updateStatus, drift/remote detection, totalAlerts, expandedEvents, and in-flight delivery/harness metadata', () => {
    const store = createPanelStore({ isInHost: false });
    assert.equal(store.state.updateStatus, null);
    assert.equal(store.hasAvailableUpdate(), false);
    assert.equal(store.isDriftOnlyUpdate(), false);
    assert.equal(store.state.totalAlerts, 0);
    assert.equal(store.state.totalAlertsAll, 0);
    assert.ok(store.state.expandedEvents instanceof Set);

    // Remote update available
    store.applyUpdateStatus({
      status: 'update_available',
      available: true,
      driftDetected: false,
      behindCount: 2,
      canFastForward: true,
      remoteVersion: '0.4.0',
      localVersion: '0.3.0',
      mode: 'notify',
    });
    assert.equal(store.hasAvailableUpdate(), true);
    assert.equal(store.isDriftOnlyUpdate(), false);

    // Local plugin drift only
    store.applyUpdateStatus({
      status: 'drift_detected',
      available: true,
      driftDetected: true,
      behindCount: 0,
      canFastForward: false,
      localVersion: '0.4.0',
      installedVersion: '0.3.0',
    });
    assert.equal(store.hasAvailableUpdate(), true);
    assert.equal(store.isDriftOnlyUpdate(), true);

    // Off mode or restarting suppresses reminder dot
    store.applyUpdateStatus({ restarting: true });
    assert.equal(store.hasAvailableUpdate(), false);
    store.applyUpdateStatus({ restarting: false, mode: 'off' });
    assert.equal(store.hasAvailableUpdate(), false);

    // Busy phase tracking
    store.setUpdateBusy(true, 'applying');
    assert.equal(store.state.updateBusy, true);
    assert.equal(store.state.updatePhase, 'applying');
    store.setUpdateBusy(false);
    assert.equal(store.state.updateBusy, false);
    assert.equal(store.state.updatePhase, 'idle');

    // totalAlerts hydration + delivery & harness preservation on inFlight items
    const claudeItem = {
      key: 'claude-api::P1',
      leadName: 'claude-api',
      decisionId: 'P1',
      title: '切换缓存策略',
      owner: 'sess-claude-1',
      harness: 'claude',
    };
    store.applyServerDecisions({
      currentLead: null,
      instances: [{ name: 'claude-api', harness: 'claude', pendingCount: 1, alertCount: 2 }],
      decisions: [claudeItem],
      inFlightItems: [],
      totalAlerts: 2,
      totalAlertsAll: 3,
    });
    assert.equal(store.state.totalAlerts, 2);
    assert.equal(store.state.totalAlertsAll, 3);

    const queued = store.enqueuePendingUndo(claudeItem, { selectedOption: '启用 LRU', note: '' });
    store.beginCommitUndo(queued.entry, 5000);
    store.setLocalInFlightDelivery(claudeItem.key, 'inbox_queued');
    const localCombined = store.getCombinedInFlight();
    assert.equal(localCombined.length, 1);
    assert.equal(localCombined[0].delivery, 'inbox_queued');
    assert.equal(localCombined[0].harness, 'claude');

    // Server inFlight also preserves delivery & harness
    store.applyServerDecisions({
      currentLead: null,
      instances: [{ name: 'claude-api', harness: 'claude', pendingCount: 0, alertCount: 1 }],
      decisions: [],
      inFlightItems: [
        {
          key: 'claude-api::P1',
          leadName: 'claude-api',
          decisionId: 'P1',
          title: '切换缓存策略',
          owner: 'sess-claude-1',
          harness: 'claude',
          delivery: 'inbox_queued',
          sentAtMs: 5010,
        },
      ],
      totalAlerts: 1,
      totalAlertsAll: 1,
    });
    assert.equal(store.state.localInFlight.size, 0);
    assert.equal(store.getCombinedInFlight()[0].persisted, true);
    assert.equal(store.getCombinedInFlight()[0].delivery, 'inbox_queued');
    assert.equal(store.getCombinedInFlight()[0].harness, 'claude');

    // Overview updates alert counters & expandedEvents toggles cleanly
    store.applyServerOverview({
      ok: true,
      instances: [],
      totalInProgress: 2,
      totalInProgressAll: 2,
      totalAlerts: 4,
      totalAlertsAll: 5,
    });
    assert.equal(store.state.totalAlerts, 4);
    assert.equal(store.state.totalAlertsAll, 5);
    assert.equal(store.toggleEventsExpanded('claude-api'), true);
    assert.equal(store.state.expandedEvents.has('claude-api'), true);
    assert.equal(store.toggleEventsExpanded('claude-api'), false);
    assert.equal(store.toggleEventsExpanded(''), false);
  });
});

describe('v0.4.0 presentation helpers — Undo summary, Watchdog health badges, Harness badges, audit log, update menu, Quick Look sync', () => {
  test('formatHarnessBadge omits Antigravity and formats Claude/Codex/Cursor cleanly', () => {
    assert.equal(formatHarnessBadge('antigravity'), null);
    assert.equal(formatHarnessBadge(''), null);
    assert.equal(formatHarnessBadge(null), null);
    assert.deepEqual(formatHarnessBadge('claude'), { id: 'claude', label: 'Claude' });
    assert.deepEqual(formatHarnessBadge('CODEX'), { id: 'codex', label: 'Codex' });
    assert.deepEqual(formatHarnessBadge('Cursor'), { id: 'cursor', label: 'Cursor' });
    assert.equal(formatHarnessBadge('unknown-tool'), null);
  });

  test('formatHealthBadge classifies all five Watchdog statuses accurately', () => {
    assert.equal(formatElapsedCompact(30_000), '<1m');
    assert.equal(formatElapsedCompact(32 * 60_000), '32m');
    assert.equal(formatElapsedCompact(95 * 60_000), '1h35m');
    assert.equal(formatElapsedCompact(26 * 3600_000), '1d2h');

    assert.deepEqual(
      formatHealthBadge({ healthStatus: 'ready_to_collect', readySummaryFile: 'reports/T1-1.summary.md' }),
      { status: 'ready_to_collect', label: '待验收', tone: 'ready', summaryFile: 'reports/T1-1.summary.md' },
    );
    assert.deepEqual(
      formatHealthBadge({ healthStatus: 'stalled', elapsedMs: 42 * 60_000 }),
      { status: 'stalled', label: '疑似停滞 · 42m', tone: 'amber', summaryFile: null },
    );
    assert.deepEqual(
      formatHealthBadge({ healthStatus: 'blocked', blockingDeps: ['T1', 'T2'] }),
      { status: 'blocked', label: '等 T1, T2', tone: 'muted', summaryFile: null },
    );
    assert.deepEqual(
      formatHealthBadge({ healthStatus: 'next_ready' }),
      { status: 'next_ready', label: '可启动', tone: 'accent', summaryFile: null },
    );
    assert.deepEqual(
      formatHealthBadge({ healthStatus: 'active' }),
      { status: 'active', label: '', tone: 'neutral', summaryFile: null },
    );
  });

  test('formatUndoSummary displays concrete destination and chosen option', () => {
    assert.equal(formatUndoSummary([]), '');
    assert.equal(
      formatUndoSummary([
        { item: { leadName: 'frontend', title: 'CI 失败' }, selectedOption: '修复并重发 PR', note: '' },
      ]),
      '已发 frontend · 修复并重发 PR',
    );
    assert.equal(
      formatUndoSummary([
        { item: { leadName: 'backend', title: '接口调整' }, selectedOption: '', note: '先保留旧字段兼容一周再下线' },
      ]),
      '已发 backend · 先保留旧字段兼容一周再下线',
    );
    assert.equal(
      formatUndoSummary([
        { item: { leadName: 'fe', title: 'A' }, selectedOption: '方案 A', note: '' },
        { item: { leadName: 'be', title: 'B' }, selectedOption: '方案 B', note: '' },
      ]),
      '已发 2 项 · 最新：be · 方案 B',
    );
  });

  test('formatAuditEvent and formatUpdateMenuDescriptor cover audit types and update states', () => {
    const now = 1_766_600_000_000;
    const sent = formatAuditEvent(
      {
        type: 'decision_sent',
        ts: now - 5 * 60_000,
        title: '合并方案',
        selectedOption: '直接合并',
        delivery: 'inbox_queued',
      },
      now,
    );
    assert.equal(sent.action, '已拍板');
    assert.equal(sent.deliveryLabel, 'inbox');
    assert.equal(sent.timeLabel, '5min 前');
    assert.ok(sent.detail.includes('合并方案'));
    assert.ok(sent.detail.includes('直接合并'));

    const snoozed = formatAuditEvent({ type: 'decision_snoozed', ts: now - 60_000, decisionId: 'P2', duration: '1h' }, now);
    assert.equal(snoozed.action, '已延后');
    assert.equal(snoozed.detail, 'P2 · 1 小时后');

    const cleared = formatAuditEvent({ type: 'ack_cleared', ts: now - 30_000, decisionId: 'P3' }, now);
    assert.equal(cleared.action, '放回队列');
    assert.equal(cleared.detail, 'P3');

    const remoteDesc = formatUpdateMenuDescriptor({
      status: 'update_available',
      available: true,
      behindCount: 3,
      canFastForward: true,
      remoteVersion: '0.4.0',
    });
    assert.equal(remoteDesc.isAvailable, true);
    assert.equal(remoteDesc.label, '发现新版本 · 一键更新');
    assert.equal(remoteDesc.meta, 'v0.4.0');

    const driftDesc = formatUpdateMenuDescriptor({
      status: 'drift_detected',
      available: true,
      driftDetected: true,
      localVersion: '0.4.0',
    });
    assert.equal(driftDesc.isAvailable, true);
    assert.equal(driftDesc.isDriftOnly, true);
    assert.equal(driftDesc.label, '本地代码已更新 · 同步插件');

    const upToDateDesc = formatUpdateMenuDescriptor({ status: 'up_to_date', available: false });
    assert.equal(upToDateDesc.isAvailable, false);
    assert.equal(upToDateDesc.label, '检查更新');
    assert.equal(upToDateDesc.meta, '已是最新');
  });

  test('findPreviewableEvidenceIndex prefers matching kind, skips links, and returns -1 when none exist', () => {
    const itemWithMixed = {
      evidences: [
        { kind: 'link', url: 'https://example.com' },
        { kind: 'report', rawTarget: 'reports/T1.md' },
        { kind: 'image', rawTarget: 'reports/shot.png' },
      ],
    };
    assert.equal(findPreviewableEvidenceIndex(itemWithMixed), 1);
    assert.equal(findPreviewableEvidenceIndex(itemWithMixed, 'image'), 2);
    assert.equal(findPreviewableEvidenceIndex(itemWithMixed, 'video'), 1);

    assert.equal(
      findPreviewableEvidenceIndex({ evidences: [{ kind: 'link', url: 'https://example.com' }] }),
      -1,
    );
    assert.equal(findPreviewableEvidenceIndex({ evidences: [] }), -1);
  });
});

describe('Modular frontend ESM/CSS integrity, zero broken links & strict <= 450 line budget', async () => {
  const { execFileSync } = await import('node:child_process');
  const { existsSync, readdirSync, readFileSync } = await import('node:fs');
  const { dirname, join, resolve } = await import('node:path');
  const { fileURLToPath } = await import('node:url');

  const panelDir = resolve(dirname(fileURLToPath(import.meta.url)), '../plugins/dev-lead-panel/sidecars/panel');

  function walkPanelFiles(dir, out = []) {
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      const full = join(dir, entry.name);
      if (entry.isDirectory()) walkPanelFiles(full, out);
      else out.push(full);
    }
    return out;
  }

  test('every .mjs/.js/.css file under sidecars/panel is strictly <= 450 lines and passes syntax check', () => {
    const allFiles = walkPanelFiles(panelDir);
    const checkedCode = allFiles.filter((f) => /\.(?:mjs|js|css)$/.test(f));
    assert.ok(checkedCode.length >= 25, `expected modular panel files, got ${checkedCode.length}`);

    for (const file of checkedCode) {
      const lineCount = readFileSync(file, 'utf-8').split(/\r?\n/).length - 1;
      assert.ok(lineCount <= 450, `${file} has ${lineCount} lines (must be <= 450)`);
      if (file.endsWith('.js') || file.endsWith('.mjs')) {
        execFileSync(process.execPath, ['--check', file], { encoding: 'utf-8' });
      }
      if (file.endsWith('.css')) {
        const css = readFileSync(file, 'utf-8');
        const opens = (css.match(/\{/g) || []).length;
        const closes = (css.match(/\}/g) || []).length;
        assert.equal(opens, closes, `${file} has unbalanced CSS braces`);
      }
    }
  });

  test('index.html CSS/JS links and all relative ESM imports resolve to real files with zero broken links', () => {
    const html = readFileSync(join(panelDir, 'index.html'), 'utf-8');
    const cssLinks = [...html.matchAll(/<link\s+rel="stylesheet"\s+href="([^"]+)"/g)].map((m) => m[1]);
    assert.ok(cssLinks.length >= 8, 'index.html should load modular /styles/*.css files');
    const routerSrc = readFileSync(join(panelDir, 'lib', 'http', 'router.mjs'), 'utf-8');

    for (const href of cssLinks) {
      assert.ok(href.startsWith('/styles/'), `unexpected stylesheet href: ${href}`);
      const rel = href.slice(1);
      assert.equal(existsSync(join(panelDir, rel)), true, `missing stylesheet on disk: ${rel}`);
      assert.ok(routerSrc.includes(`'${rel.replace('styles/', '')}'`), `router.mjs missing CSS asset: ${rel}`);
    }

    const jsFiles = walkPanelFiles(panelDir).filter((f) => f.endsWith('.js'));
    for (const file of jsFiles) {
      const src = readFileSync(file, 'utf-8');
      for (const m of src.matchAll(/(?:import|export)\s+[^'"]*?from\s+['"](\.[^'"]+)['"]/g)) {
        const target = resolve(dirname(file), m[1]);
        assert.equal(existsSync(target), true, `broken ESM import ${m[1]} in ${file}`);
      }
    }
  });
});

describe('Phase 4 controlled SDUI plugin slots — 6 primitives, 4 slots, unknown chart_v2 fallback & URL/XSS defense', () => {
  test('sanitizePluginUrl allows only http(s) and blocks javascript:/data:/vbscript:', () => {
    assert.equal(sanitizePluginUrl('https://github.com/rayyyduan/dev-lead/pull/42'), 'https://github.com/rayyyduan/dev-lead/pull/42');
    assert.equal(sanitizePluginUrl('http://127.0.0.1:8080/report'), 'http://127.0.0.1:8080/report');
    assert.equal(sanitizePluginUrl('javascript:alert(1)'), null);
    assert.equal(sanitizePluginUrl('  JAVASCRIPT:alert(1) '), null);
    assert.equal(sanitizePluginUrl('data:text/html,<script>alert(1)</script>'), null);
    assert.equal(sanitizePluginUrl('vbscript:msgbox(1)'), null);
    assert.equal(sanitizePluginUrl('file:///etc/passwd'), null);
    assert.equal(sanitizePluginUrl(''), null);
  });

  test('normalizePluginSlots and store stay backward compatible with old snapshots lacking pluginSlots', () => {
    assert.deepEqual(normalizePluginSlots(null), {
      topbarBadges: [],
      overviewCards: [],
      decisionMetaByKey: {},
      drawerTabs: [],
    });
    assert.equal(renderTopbarBadgesHtml([]), '');
    assert.equal(renderOverviewPluginCardsHtml([]), '');
    assert.equal(renderDecisionMetaRowsHtml([]), '');
    assert.equal(renderDrawerTabsHtml([]), '');

    const store = createPanelStore({ isInHost: false });
    store.applyServerDecisions({ instances: [], decisions: [], inFlightItems: [] });
    assert.deepEqual(store.state.pluginSlots.overviewCards, []);

    store.applyServerOverview({
      ok: true,
      instances: [],
      pluginSlots: {
        topbarBadges: [{ pluginId: 'builtin.protected-device-guard', cardId: 'g1', kind: 'badge', title: '真机保护', payload: { label: '真机保护 ON' } }],
        overviewCards: [],
        decisionMetaByKey: {},
        drawerTabs: [],
      },
    });
    assert.equal(store.state.pluginSlots.topbarBadges.length, 1);
  });

  test('renders all 6 v1 primitives safely, neutralizes XSS/javascript: URLs, and degrades unknown kind chart_v2 cleanly', () => {
    // 1. alert_list with allowlisted action button & safe/unsafe URLs
    const alertHtml = renderOverviewPluginCardsHtml(
      [
        {
          pluginId: 'builtin.github-intake',
          cardId: 'github-stale-prs',
          kind: 'alert_list',
          title: 'GitHub 滞留 PR (1)',
          fallbackText: 'PR #42 已滞留 36h',
          severity: 'warn',
          allowedActions: ['refresh_now'],
          payload: {
            items: [
              { label: 'PR #42 修复登录态', meta: '已滞留 36h', url: 'https://github.com/org/repo/pull/42', severity: 'warn' },
              { label: '恶意链接测试', url: 'javascript:alert(99)', severity: 'danger' },
            ],
          },
        },
      ],
      { busyKey: '' },
    );
    assert.ok(alertHtml.includes('data-plugin-action="refresh_now"'));
    assert.ok(alertHtml.includes('立即刷新'));
    assert.ok(alertHtml.includes('href="https://github.com/org/repo/pull/42"'));
    assert.ok(!alertHtml.includes('javascript:alert(99)'));

    // 2. link card blocks javascript: URL cleanly
    const badLinkHtml = renderPluginCardHtml({
      pluginId: 'local.demo',
      cardId: 'bad-link',
      kind: 'link',
      title: '外链测试',
      fallbackText: '跳转',
      payload: { label: '点我', url: 'javascript:alert(1)' },
    });
    assert.ok(!badLinkHtml.includes('href='));
    assert.ok(badLinkHtml.includes('is-blocked'));

    // 3. markdown_card reuses XSS-safe markdown renderer
    const mdHtml = renderPluginCardHtml({
      pluginId: 'local.demo',
      cardId: 'md-1',
      kind: 'markdown_card',
      title: '巡检说明',
      payload: { markdown: '**安全加粗** <script>evil()</script> [坏链](javascript:x)' },
    });
    assert.ok(mdHtml.includes('<strong>安全加粗</strong>'));
    assert.ok(!mdHtml.includes('<script>'));
    assert.ok(!mdHtml.includes('href="javascript:'));

    // 4. stat_row, key_value, badge, decision_meta_row & drawer_tab
    const statHtml = renderPluginCardHtml({
      pluginId: 'local.demo',
      cardId: 'st-1',
      kind: 'stat_row',
      title: '构建指标',
      payload: { stats: [{ label: '通过率', value: '98%' }] },
    });
    assert.ok(statHtml.includes('98%'));

    const metaCards = getDecisionMetaCards(
      {
        decisionMetaByKey: {
          'fe::P1': [
            {
              pluginId: 'builtin.github-intake',
              cardId: 'fe::P1',
              kind: 'key_value',
              title: 'GitHub PR #42',
              severity: 'ready',
              payload: { entries: [{ key: '状态', value: 'CI 通过', url: 'https://github.com/org/repo/pull/42' }] },
            },
          ],
        },
      },
      'fe::P1',
    );
    const metaHtml = renderDecisionMetaRowsHtml(metaCards);
    assert.ok(metaHtml.includes('GitHub PR #42'));
    assert.ok(metaHtml.includes('https://github.com/org/repo/pull/42'));

    const drawerHtml = renderDrawerTabsHtml(
      [{ pluginId: 'local.demo', cardId: 'tab-1', kind: 'badge', title: '状态页', payload: { label: '在线' } }],
      { activeIndex: 0, expanded: true },
    );
    assert.ok(drawerHtml.includes('状态页'));
    assert.ok(drawerHtml.includes('在线'));

    // 5. Mandatory forward-compatible fallback for unknown future `kind: "chart_v2"`
    const futureHtml = renderPluginCardHtml({
      pluginId: 'future.metrics',
      cardId: 'future-chart-v2',
      kind: 'chart_v2',
      title: 'PR 合并趋势 <img src=x onerror=alert(1)>',
      fallbackText: '近 7 日 PR 合并率 94%（测试未知组件降级展示）',
      severity: 'info',
      payload: { series: [90, 94] },
    });
    assert.ok(futureHtml.includes('data-fallback-kind="chart_v2"'));
    assert.ok(futureHtml.includes('近 7 日 PR 合并率 94%（测试未知组件降级展示）'));
    assert.ok(futureHtml.includes(UNKNOWN_KIND_FALLBACK_NOTE));
    assert.ok(!futureHtml.includes('<img '));
    assert.ok(futureHtml.includes('&lt;img src=x onerror=alert(1)&gt;'));
  });
});

describe('client/render-mobile.js — 4-zone mobile PWA layout, touch rules, and idempotent retry', () => {
  test('auto-switches at <720px or ?view=mobile and allows desktop/mobile override', () => {
    assert.equal(MOBILE_BREAKPOINT_PX, 720);
    assert.equal(resolveLayoutMode({ viewportWidth: 390 }), 'mobile');
    assert.equal(resolveLayoutMode({ viewportWidth: 719 }), 'mobile');
    assert.equal(resolveLayoutMode({ viewportWidth: 720 }), 'desktop');
    assert.equal(resolveLayoutMode({ viewportWidth: 1440 }), 'desktop');
    assert.equal(resolveLayoutMode({ viewportWidth: 1440, queryView: 'mobile' }), 'mobile');
    assert.equal(resolveLayoutMode({ viewportWidth: 390, queryView: 'desktop' }), 'desktop');
    assert.equal(resolveLayoutMode({ viewportWidth: 1440, userPreference: 'mobile' }), 'mobile');
    assert.equal(resolveLayoutMode({ viewportWidth: 390, isInHost: true }), 'desktop');
  });

  test('buckets all 4 mobile zones accurately with <=3 brief lines, recommended option, and evidence badges', () => {
    const dec = {
      key: 'app::P1',
      leadName: 'app',
      decisionId: 'P1',
      title: '是否合并灰度 PR？',
      body: '第一行背景\n第二行背景\n第三行背景\n第四行应截断',
      options: [
        { key: 'A', label: '立即合并', detail: '测试全绿', recommended: true },
        { key: 'B', label: '推迟明天', detail: '', recommended: false },
      ],
      sinceMs: 1000,
    };
    assert.deepEqual(extractMobileBriefLines(dec, 3), ['第一行背景', '第二行背景', '第三行背景']);
    assert.equal(findRecommendedOption(dec)?.key, 'A');

    const zones = collectMobileFourZones({
      decisions: [dec],
      overviewData: {
        instances: [
          {
            name: 'app',
            inProgress: [
              { id: 't1', code: 'T1', title: '构建失败', lifecycleState: 'failed', lastError: 'exit 1' },
              { id: 't2', code: 'T2', title: '超期任务', lifecycleState: 'running', healthObservation: 'overdue' },
              { id: 't3', code: 'T3', title: '待验收功能', lifecycleState: 'awaiting_review', verificationLevel: 'RUNTIME_VERIFIED', readySummaryFile: 'reports/T3.summary.md' },
              { id: 't4', code: 'T4', title: '正常推进', lifecycleState: 'running', healthObservation: 'observed_running' },
            ],
          },
        ],
      },
      receipts: [],
      nowMs: 2000,
    });

    assert.equal(zones.decisionsWaiting.length, 1);
    assert.equal(zones.exceptions.length, 2);
    assert.equal(zones.awaitingReview.length, 1);
    assert.equal(zones.awaitingReview[0].verificationBadge.level, 'RUNTIME_VERIFIED');
    assert.equal(zones.awaitingReview[0].previewReportFile, 'reports/T3.md');
    assert.equal(zones.totalActiveTasks, 4);
    assert.equal(formatDeliveryStateMeta('queued').canUndo, true);
    assert.equal(formatDeliveryStateMeta('applied').canUndo, false);
    assert.equal(formatVerificationBadge('TEST_VERIFIED').cls, 'is-warn');
  });

  test('weak-network retry reuses the exact same requestId and stops immediately on 409 conflicts', async () => {
    const seenRequestIds = [];
    let calls = 0;
    const out = await submitWithIdempotentRetry(
      async (payload) => {
        calls += 1;
        seenRequestIds.push(payload.requestId);
        if (calls < 3) {
          const err = new Error('network timeout');
          err.status = 503;
          throw err;
        }
        return { ok: true, deliveryId: 'del-retry-1', deliveryState: 'queued' };
      },
      { key: 'app::P1', selectedOption: '立即合并', requestId: 'req-fixed-weaknet-1' },
      { maxAttempts: 3, retryDelayMs: 1, sleepFn: async () => {} },
    );
    assert.equal(calls, 3);
    assert.equal(out.requestId, 'req-fixed-weaknet-1');
    assert.deepEqual(seenRequestIds, ['req-fixed-weaknet-1', 'req-fixed-weaknet-1', 'req-fixed-weaknet-1']);

    let conflictCalls = 0;
    await assert.rejects(
      () =>
        submitWithIdempotentRetry(
          async () => {
            conflictCalls += 1;
            const err = new Error('version conflict');
            err.status = 409;
            throw err;
          },
          { key: 'app::P1', selectedOption: 'A', requestId: 'req-conflict-1' },
          { maxAttempts: 3, retryDelayMs: 1, sleepFn: async () => {} },
        ),
      /version conflict/,
    );
    assert.equal(conflictCalls, 1);
  });

  test('mobile.css enforces >=44px touch buttons and render-mobile.js omits any chat/code input box', async () => {
    const { readFileSync } = await import('node:fs');
    const mobileCss = readFileSync(new URL('../plugins/dev-lead-panel/sidecars/panel/styles/mobile.css', import.meta.url), 'utf-8');
    const mobileJs = readFileSync(new URL('../plugins/dev-lead-panel/sidecars/panel/client/render-mobile.js', import.meta.url), 'utf-8');

    const optMatch = mobileCss.match(/\.mobile-opt-btn\s*\{[^}]*min-height:\s*(\d+)px/);
    assert.ok(optMatch && Number(optMatch[1]) >= 44, 'mobile option button must be >= 44px');
    const undoMatch = mobileCss.match(/\.mobile-undo-btn[\s\S]*?min-height:\s*(\d+)px/);
    assert.ok(undoMatch && Number(undoMatch[1]) >= 44, 'mobile undo/action button must be >= 44px');
    assert.ok(!/<textarea\b/i.test(mobileJs), 'mobile view must NOT render any chat/coding textarea');
    assert.ok(!/<input\b/i.test(mobileJs), 'mobile view must NOT render any chat/coding input box');
    assert.ok(mobileJs.includes('mobile-all-tasks-details'), 'mobile view must include collapsed <details> all tasks zone');
  });
});



