/**
 * Pure Node unit tests for frontend layered client modules:
 *   - client/format.js (XSS-safe Markdown renderer, wait-time & clock formatting)
 *   - client/store.js  (host vs standalone scope isolation, undo state machine,
 *                       transition guard, persisted in-flight reconciliation, report cache)
 */

import assert from 'node:assert/strict';
import { describe, test } from 'node:test';

import {
  buildClientBundle,
  createClientBundler,
  transformEsmModule,
} from '../plugins/dev-lead-panel/sidecars/panel/lib/http/client-bundle.mjs';
import { createRequestHandler } from '../plugins/dev-lead-panel/sidecars/panel/lib/http/router.mjs';
import {
  DEFAULT_FETCH_TIMEOUT_MS,
  DEFAULT_HEALTH_TIMEOUT_MS,
  createPanelApi,
} from '../plugins/dev-lead-panel/sidecars/panel/client/api.js';
import {
  RELOAD_REQUIRED_MESSAGE,
  createBootRecovery,
} from '../plugins/dev-lead-panel/sidecars/panel/client/boot-recovery.js';
import { createMobileController } from '../plugins/dev-lead-panel/sidecars/panel/client/mobile-controller.js';
import { createRenderer } from '../plugins/dev-lead-panel/sidecars/panel/client/renderer.js';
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
  stripMarkdownInline,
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

describe('T17 anti-blank-panel — boot-guard, API timeout/status, SSE pid & 401 non-silent recovery', () => {
  test('index.html loads /boot-guard.js after /preload.js and before classic /app.bundle.js with zero inline or module scripts', async () => {
    const { readFileSync } = await import('node:fs');
    const html = readFileSync(new URL('../plugins/dev-lead-panel/sidecars/panel/index.html', import.meta.url), 'utf-8');
    const scriptTags = [...html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi)];
    assert.equal(scriptTags.length, 3, 'index.html should only load preload.js, boot-guard.js, and app.bundle.js');
    for (const [, attrs, inner] of scriptTags) {
      assert.ok(/\bsrc="\/[^"]+\.js"/.test(attrs), `script tag must load external src, got: <script${attrs}>`);
      assert.ok(!/\btype\s*=\s*["']module["']/i.test(attrs), `index.html must not use type="module": <script${attrs}>`);
      assert.equal(inner.trim(), '', 'index.html must not contain inline script code');
    }
    const preloadIdx = html.indexOf('<script src="/preload.js"></script>');
    const guardIdx = html.indexOf('<script src="/boot-guard.js"></script>');
    const appIdx = html.indexOf('<script id="panel-app-script" src="/app.bundle.js"></script>');
    assert.ok(preloadIdx > 0 && guardIdx > preloadIdx && appIdx > guardIdx, 'script order must be preload -> boot-guard -> app.bundle');
    assert.match(html, /<div id="boot-state" class="boot-state"/, '#boot-state must be visible by default without .hidden');
  });

  test('boot-guard.js catches script errors, unhandledrejections, scrubs tokens, and runs 5s watchdog cleanly', async () => {
    const { readFileSync } = await import('node:fs');
    const vm = await import('node:vm');
    const guardSrc = readFileSync(new URL('../plugins/dev-lead-panel/sidecars/panel/boot-guard.js', import.meta.url), 'utf-8');

    function createFakeDom() {
      const elements = new Map();
      const makeEl = (id, initialClasses = []) => {
        const cls = new Set(initialClasses);
        const listeners = new Map();
        const el = {
          id,
          textContent: '',
          classList: {
            add: (...xs) => xs.forEach((x) => cls.add(x)),
            remove: (...xs) => xs.forEach((x) => cls.delete(x)),
            contains: (x) => cls.has(x),
            toggle: (x, force) => {
              if (force === undefined) {
                if (cls.has(x)) cls.delete(x);
                else cls.add(x);
              } else if (force) cls.add(x);
              else cls.delete(x);
            },
          },
          addEventListener: (ev, fn) => {
            if (!listeners.has(ev)) listeners.set(ev, []);
            listeners.get(ev).push(fn);
          },
          dispatch: (ev, payload) => {
            for (const fn of listeners.get(ev) || []) fn(payload);
          },
        };
        elements.set(id, el);
        return el;
      };
      makeEl('boot-state', ['boot-state']);
      makeEl('boot-title', ['boot-title']);
      makeEl('boot-detail', ['boot-detail', 'hidden']);
      makeEl('boot-actions', ['boot-actions', 'hidden']);
      makeEl('btn-boot-retry', ['boot-action-btn', 'hidden']);
      makeEl('btn-boot-reload', ['boot-action-btn', 'is-primary']);
      makeEl('panel-app-script', []);

      const winListeners = new Map();
      const timers = new Map();
      let nextTimerId = 1;
      let reloadCount = 0;

      const win = {
        location: { reload: () => { reloadCount += 1; } },
        addEventListener: (ev, fn) => {
          if (!winListeners.has(ev)) winListeners.set(ev, new Set());
          winListeners.get(ev).add(fn);
        },
        removeEventListener: (ev, fn) => winListeners.get(ev)?.delete(fn),
      };
      const doc = {
        readyState: 'complete',
        getElementById: (id) => elements.get(id) || null,
        addEventListener: () => {},
      };
      const ctx = vm.createContext({
        window: win,
        document: doc,
        setTimeout: (fn, ms) => {
          const id = nextTimerId++;
          timers.set(id, { fn, ms });
          return id;
        },
        clearTimeout: (id) => timers.delete(id),
      });
      vm.runInContext(guardSrc, ctx);
      return {
        win,
        elements,
        timers,
        getReloadCount: () => reloadCount,
        fireWin: (ev, payload) => {
          for (const fn of [...(winListeners.get(ev) || [])]) fn(payload);
        },
      };
    }

    // 1. 5s watchdog fires when unbooted, and reload button works
    const envTimeout = createFakeDom();
    assert.equal(envTimeout.win.__DEV_LEAD_PANEL_BOOTED__, false);
    assert.equal(envTimeout.timers.size, 1);
    const [timerEntry] = [...envTimeout.timers.values()];
    assert.equal(timerEntry.ms, 5000);
    timerEntry.fn();
    assert.equal(envTimeout.elements.get('boot-state').classList.contains('is-error'), true);
    assert.match(envTimeout.elements.get('boot-title').textContent, /超时/);
    assert.equal(envTimeout.elements.get('boot-actions').classList.contains('hidden'), false);
    envTimeout.elements.get('btn-boot-reload').dispatch('click');
    assert.equal(envTimeout.getReloadCount(), 1);

    // 2. Unhandled rejection scrubs token= secrets and cancels watchdog so real error is never overwritten
    const envRej = createFakeDom();
    envRej.fireWin('unhandledrejection', { reason: new Error('failed GET /api/events?token=super-secret-xyz&foo=1') });
    assert.equal(envRej.timers.size, 0);
    assert.ok(!envRej.elements.get('boot-detail').textContent.includes('super-secret-xyz'));
    assert.ok(envRej.elements.get('boot-detail').textContent.includes('token=***'));

    // 3. Script element error displays clear load failure
    const envScript = createFakeDom();
    envScript.elements.get('panel-app-script').dispatch('error', {});
    assert.match(envScript.elements.get('boot-title').textContent, /脚本加载失败/);
    assert.equal(envScript.timers.size, 0);

    // 4. MARK_BOOTED hides #boot-state, clears watchdog, and sets __DEV_LEAD_PANEL_BOOTED__
    const envOk = createFakeDom();
    envOk.win.__DEV_LEAD_PANEL_MARK_BOOTED__();
    assert.equal(envOk.win.__DEV_LEAD_PANEL_BOOTED__, true);
    assert.equal(envOk.timers.size, 0);
    assert.equal(envOk.elements.get('boot-state').classList.contains('hidden'), true);
  });

  test('client/api.js enforces AbortController timeout, preserves keepalive, and attaches err.status', async () => {
    assert.equal(DEFAULT_FETCH_TIMEOUT_MS, 12_000);

    // 1. Timeout aborts hung request and raises clear timeout error
    let observedSignal = null;
    const hungFetch = (_url, opts) =>
      new Promise((_resolve, reject) => {
        observedSignal = opts.signal;
        opts.signal?.addEventListener('abort', () => reject(Object.assign(new Error('Aborted'), { name: 'AbortError' })));
      });
    const apiTimeout = createPanelApi({ isInHost: false, fetchTimeoutMs: 30, fetchImpl: hungFetch, windowRef: {} });
    await assert.rejects(
      () => apiTimeout.fetchDecisions({ scope: 'all' }),
      (err) => err.isTimeout === true && err.code === 'ETIMEDOUT' && /超时/.test(err.message),
    );
    assert.equal(observedSignal?.aborted, true);

    // 2. Keepalive skips AbortController timeout signal
    let keepaliveSignal = 'unset';
    const keepaliveFetch = async (_url, opts) => {
      keepaliveSignal = opts.signal;
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    };
    const apiKeepalive = createPanelApi({ isInHost: false, fetchTimeoutMs: 30, fetchImpl: keepaliveFetch, windowRef: {} });
    await apiKeepalive.sidecarFetch('/api/decide', { method: 'POST', keepalive: true, body: '{}' });
    assert.equal(keepaliveSignal, undefined);

    // 3. fetchDecisions and fetchOverview mount err.status even on non-JSON 401/502 responses
    const unauthorizedFetch = async () => ({
      ok: false,
      status: 401,
      json: async () => { throw new SyntaxError('not json'); },
    });
    const api401 = createPanelApi({ isInHost: false, fetchImpl: unauthorizedFetch, windowRef: {} });
    await assert.rejects(() => api401.fetchDecisions({ scope: 'all' }), (err) => err.status === 401);
    await assert.rejects(() => api401.fetchOverview({ scope: 'all' }), (err) => err.status === 401);
  });

  test('client/api.js SSE tracks connected pid and probes /health after repeated failures', async () => {
    const createdSources = [];
    class FakeEventSource {
      constructor(url) {
        this.url = url;
        this.listeners = new Map();
        this.closed = false;
        createdSources.push(this);
      }
      addEventListener(name, fn) {
        if (!this.listeners.has(name)) this.listeners.set(name, []);
        this.listeners.get(name).push(fn);
      }
      emit(name, data) {
        for (const fn of this.listeners.get(name) || []) fn({ data: JSON.stringify(data) });
      }
      close() {
        this.closed = true;
      }
    }

    let currentHealthPid = 1001;
    const mockFetch = async (url) => {
      if (url === '/health') {
        return { ok: true, status: 200, json: async () => ({ ok: true, pid: currentHealthPid }) };
      }
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    };

    const connectedEvents = [];
    const restartEvents = [];
    const api = createPanelApi({
      isInHost: false,
      fetchImpl: mockFetch,
      windowRef: {},
      eventSourceCtor: FakeEventSource,
    });
    const sse = api.createSseController({
      onConnected: (p) => connectedEvents.push(p),
      onServerRestart: (info) => restartEvents.push(info),
      retryDelayMs: 10,
      healthProbeAfterFailures: 2,
    });

    try {
      sse.connect();
      assert.equal(createdSources.length, 1);
      createdSources[0].emit('connected', { ok: true, ts: 1, pid: 1001 });
      assert.equal(connectedEvents.length, 1);
      assert.equal(restartEvents.length, 0);

      // Simulate Sidecar restart to new PID + 2 consecutive SSE failures -> /health probe detects PID change
      currentHealthPid = 2002;
      createdSources[0].onerror();
      await new Promise((r) => setTimeout(r, 25));
      assert.equal(createdSources.length, 2);
      createdSources[1].onerror();
      await new Promise((r) => setTimeout(r, 25));
      assert.equal(restartEvents.length, 1);
      assert.deepEqual(restartEvents[0], { prevPid: 1001, nextPid: 2002, source: 'health' });
    } finally {
      sse.close();
    }
  });

  test('client/boot-recovery.js never silences 401 or pre-boot errors, refreshes credentials once, and tracks server pid', async () => {
    const bootCalls = [];
    const toastCalls = [];
    let markedBooted = 0;

    const fakeWin = {
      __DEV_LEAD_PANEL_MARK_BOOTED__: () => { markedBooted += 1; },
      __DEV_LEAD_PANEL_SHOW_BOOT_ERROR__: (title, detail, opts) => bootCalls.push({ title, detail, opts }),
      __DEV_LEAD_PANEL_SET_BOOT_LOADING__: () => {},
    };
    const fakeRenderer = {
      showErrorToast: (msg, retryEntry, opts) => toastCalls.push({ msg, retryEntry, opts }),
    };

    // 1. runWithAuthRecovery calls tryRefreshCredentials on 401 and succeeds on retry
    let refreshCount = 0;
    let attempts = 0;
    const recovery = createBootRecovery({
      api: {
        tryRefreshCredentials: async () => {
          refreshCount += 1;
          return true;
        },
      },
      renderer: fakeRenderer,
      windowRef: fakeWin,
    });
    const res = await recovery.runWithAuthRecovery(async () => {
      attempts += 1;
      if (attempts === 1) {
        const err = new Error('unauthorized');
        err.status = 401;
        throw err;
      }
      return { ok: true };
    });
    assert.deepEqual(res, { ok: true });
    assert.equal(refreshCount, 1);
    assert.equal(attempts, 2);

    // 2. Pre-boot non-401 error is NEVER silenced even when silent=true
    const preMode = recovery.handleLoadError(new Error('backend down'), { silent: true, prefix: '加载失败', onRetry: () => {} });
    assert.equal(preMode, 'boot_error');
    assert.equal(bootCalls.length, 1);
    assert.equal(typeof bootCalls[0].opts.onRetry, 'function');

    // 3. After markBooted(), normal silent errors stay silent, but 401 is NEVER silenced
    recovery.markBooted();
    assert.equal(markedBooted, 1);
    assert.equal(recovery.hasLoadedOnce(), true);

    assert.equal(recovery.handleLoadError(new Error('transient'), { silent: true }), 'silent');
    assert.equal(toastCalls.length, 0);

    const err401 = Object.assign(new Error('unauthorized'), { status: 401 });
    assert.equal(recovery.handleLoadError(err401, { silent: true }), 'unauthorized');
    assert.equal(toastCalls.length, 1);
    assert.equal(toastCalls[0].msg, RELOAD_REQUIRED_MESSAGE);
    assert.equal(toastCalls[0].opts.showReload, true);

    // 4. Server PID change triggers callback cleanly
    const pidChanges = [];
    assert.equal(recovery.handleSseConnected({ pid: 5001 }, { onPidChanged: (x) => pidChanges.push(x) }), false);
    assert.equal(recovery.handleSseConnected({ pid: 5001 }, { onPidChanged: (x) => pidChanges.push(x) }), false);
    assert.equal(recovery.handleSseConnected({ pid: 6002 }, { onPidChanged: (x) => pidChanges.push(x) }), true);
    assert.deepEqual(pidChanges, [{ prevPid: 5001, nextPid: 6002, source: 'sse' }]);
  });

  test('boot-guard.js handles readyState=loading capture error, hides sibling views, and scrubs #token=/access_token=', async () => {
    const { readFileSync } = await import('node:fs');
    const vm = await import('node:vm');
    const guardSrc = readFileSync(new URL('../plugins/dev-lead-panel/sidecars/panel/boot-guard.js', import.meta.url), 'utf-8');

    const elements = new Map();
    const makeEl = (id, initialClasses = []) => {
      const cls = new Set(initialClasses);
      const listeners = new Map();
      const el = {
        id,
        textContent: '',
        classList: {
          add: (...xs) => xs.forEach((x) => cls.add(x)),
          remove: (...xs) => xs.forEach((x) => cls.delete(x)),
          contains: (x) => cls.has(x),
          toggle: (x, force) => {
            if (force === undefined) (cls.has(x) ? cls.delete(x) : cls.add(x));
            else if (force) cls.add(x);
            else cls.delete(x);
          },
        },
        addEventListener: (ev, fn) => {
          if (!listeners.has(ev)) listeners.set(ev, []);
          listeners.get(ev).push(fn);
        },
      };
      elements.set(id, el);
      return el;
    };
    makeEl('boot-state', ['boot-state']);
    makeEl('boot-title', ['boot-title']);
    makeEl('boot-detail', ['boot-detail', 'hidden']);
    makeEl('boot-actions', ['boot-actions', 'hidden']);
    makeEl('btn-boot-retry', ['boot-action-btn', 'hidden']);
    makeEl('btn-boot-reload', ['boot-action-btn', 'is-primary']);
    makeEl('overview-view', ['overview-view']); // Simulate visible sibling view before failure
    makeEl('empty-state', ['empty-state']);
    makeEl('triage-view', ['triage-view']);
    makeEl('mobile-view', ['mobile-view']);

    const winListeners = new Map();
    const timers = new Map();
    let nextTimerId = 1;
    const win = {
      location: { reload: () => {} },
      addEventListener: (ev, fn, capture) => {
        if (!winListeners.has(ev)) winListeners.set(ev, []);
        winListeners.get(ev).push({ fn, capture: Boolean(capture) });
      },
      removeEventListener: (ev, fn) => {
        const list = winListeners.get(ev) || [];
        winListeners.set(ev, list.filter((item) => item.fn !== fn));
      },
    };
    const doc = {
      readyState: 'loading',
      getElementById: (id) => elements.get(id) || null,
      addEventListener: () => {},
    };
    const ctx = vm.createContext({
      window: win,
      document: doc,
      setTimeout: (fn, ms) => { const id = nextTimerId++; timers.set(id, { fn, ms }); return id; },
      clearTimeout: (id) => timers.delete(id),
    });
    vm.runInContext(guardSrc, ctx);

    // #panel-app-script is NOT yet in DOM; capture-phase window error must still intercept it and hide sibling views
    const captureListeners = (winListeners.get('error') || []).filter((x) => x.capture);
    assert.equal(captureListeners.length, 1);
    captureListeners[0].fn({ target: { id: 'panel-app-script' } });
    assert.equal(timers.size, 0);
    assert.equal(elements.get('boot-state').classList.contains('is-error'), true);
    assert.equal(elements.get('overview-view').classList.contains('hidden'), true);
    assert.equal(elements.get('empty-state').classList.contains('hidden'), true);
    assert.equal(elements.get('triage-view').classList.contains('hidden'), true);
    assert.equal(elements.get('mobile-view').classList.contains('hidden'), true);

    // Scrub #token= and access_token= in boot error details
    win.__DEV_LEAD_PANEL_SHOW_BOOT_ERROR__('异常', 'url=http://127.0.0.1/#token=hash-secret&access_token=acc-secret');
    const detailText = elements.get('boot-detail').textContent;
    assert.ok(!detailText.includes('hash-secret'));
    assert.ok(!detailText.includes('acc-secret'));
    assert.ok(detailText.includes('#token=***'));
    assert.ok(detailText.includes('access_token=***'));
  });

  test('client/api.js forwards external opts.signal abort cleanly and enforces checkHealth() timeout', async () => {
    assert.equal(DEFAULT_HEALTH_TIMEOUT_MS, 5_000);

    // 1. External opts.signal aborts inner signal without turning into timeout error
    let innerSignal = null;
    const extController = new AbortController();
    const slowFetch = (_url, opts) =>
      new Promise((_resolve, reject) => {
        innerSignal = opts.signal;
        opts.signal?.addEventListener('abort', () => reject(Object.assign(new Error('External cancel'), { name: 'AbortError' })));
      });
    const api = createPanelApi({ isInHost: false, fetchTimeoutMs: 5000, fetchImpl: slowFetch, windowRef: {} });
    const reqPromise = api.sidecarFetch('/api/decisions', { method: 'GET', signal: extController.signal });
    setTimeout(() => extController.abort(), 10);
    await assert.rejects(
      () => reqPromise,
      (err) => err.name === 'AbortError' && !err.isTimeout,
    );
    assert.equal(innerSignal?.aborted, true);

    // 2. checkHealth() aborts hung /health so SSE probingHealth never locks permanently
    let healthCalls = 0;
    const healthFetch = (_url, opts) => {
      healthCalls += 1;
      if (healthCalls === 1) {
        return new Promise((_resolve, reject) => {
          opts.signal?.addEventListener('abort', () => reject(Object.assign(new Error('Aborted'), { name: 'AbortError' })));
        });
      }
      return Promise.resolve({ ok: true, status: 200, json: async () => ({ ok: true, pid: 7777 }) });
    };
    const apiHealth = createPanelApi({ isInHost: false, fetchTimeoutMs: 25, fetchImpl: healthFetch, windowRef: {} });
    await assert.rejects(() => apiHealth.checkHealth(), (err) => err.isTimeout === true);
    const secondHealth = await apiHealth.checkHealth();
    assert.equal(secondHealth.pid, 7777);
  });

  test('client/boot-recovery.js prevents double-401 infinite loops and deduplicates concurrent credential refreshes', async () => {
    // 1. Double 401: refresh succeeds, retry still returns 401 -> stops after 1 refresh & 2 attempts
    let refreshCalls = 0;
    let fnCalls = 0;
    const recDouble = createBootRecovery({
      api: { tryRefreshCredentials: async () => { refreshCalls += 1; return true; } },
      renderer: { showErrorToast: () => {} },
      windowRef: {},
    });
    await assert.rejects(
      () => recDouble.runWithAuthRecovery(async () => {
        fnCalls += 1;
        throw Object.assign(new Error('unauthorized'), { status: 401 });
      }),
      (err) => err.status === 401,
    );
    assert.equal(refreshCalls, 1);
    assert.equal(fnCalls, 2);

    // 2. Concurrent dual 401 requests share a single in-flight tryRefreshCredentials call
    let concurrentRefreshes = 0;
    let tokVersion = 1;
    const recConcurrent = createBootRecovery({
      api: {
        tryRefreshCredentials: async () => {
          concurrentRefreshes += 1;
          await new Promise((r) => setTimeout(r, 15));
          tokVersion = 2;
          return true;
        },
      },
      renderer: { showErrorToast: () => {} },
      windowRef: {},
    });
    const fetchStub = (label) => recConcurrent.runWithAuthRecovery(async () => {
      if (tokVersion < 2) throw Object.assign(new Error('unauthorized'), { status: 401 });
      return `${label}:ok`;
    });
    const [r1, r2] = await Promise.all([fetchStub('decisions'), fetchStub('overview')]);
    assert.equal(concurrentRefreshes, 1);
    assert.equal(r1, 'decisions:ok');
    assert.equal(r2, 'overview:ok');
  });

  test('renderer.renderAll() hides #boot-state and mobile-controller routes 401 to onUnauthorized & gates unbooted rerenders', async () => {
    // 1. renderer.renderAll() always hides #boot-state when displaying any business view
    const makeEl = (initialClasses = []) => {
      const cls = new Set(initialClasses);
      return {
        textContent: '',
        innerHTML: '',
        title: '',
        style: {},
        classList: {
          add: (...xs) => xs.forEach((x) => cls.add(x)),
          remove: (...xs) => xs.forEach((x) => cls.delete(x)),
          contains: (x) => cls.has(x),
          toggle: (x, force) => {
            if (force === undefined) (cls.has(x) ? cls.delete(x) : cls.add(x));
            else if (force) cls.add(x);
            else cls.delete(x);
          },
        },
        setAttribute: () => {},
        querySelector: () => null,
        querySelectorAll: () => [],
        appendChild: () => {},
      };
    };
    const domIds = [
      'app', 'boot-state', 'scope-label', 'scope-update-dot', 'scope-btn', 'tab-triage', 'tab-overview',
      'triage-tab-badge', 'overview-tab-badge', 'overview-alert-dot', 'topbar-plugin-badges',
      'inflight-anchor', 'inflight-count', 'inflight-popover', 'plugin-drawer-wrap', 'undo-bar',
      'error-bar', 'info-bar', 'toast-stack', 'queue-rail', 'queue-rail-count', 'queue-rail-list',
      'queue-strip', 'queue-pos', 'queue-progress-fill', 'btn-prev', 'btn-next', 'workspace',
      'triage-view', 'overview-view', 'overview-meta', 'overview-health-summary', 'overview-scroll',
      'empty-state', 'empty-title', 'empty-sub', 'empty-actions', 'mobile-view', 'wide-quicklook',
    ];
    const domMap = new Map(domIds.map((id) => [id, makeEl(id === 'boot-state' ? ['boot-state'] : ['hidden'])]));
    const prevDoc = globalThis.document;
    globalThis.document = { title: '', createElement: () => makeEl() };
    try {
      const store = createPanelStore({ isInHost: false });
      store.setViewMode('overview');
      store.applyServerOverview({ ok: true, instances: [], totalInProgress: 0, totalMonitors: 0 });
      const renderer = createRenderer({
        $: (id) => domMap.get(id) || null,
        store,
        api: {},
        isInHost: false,
        callbacks: { onClosePreviewSilent: () => {} },
      });
      assert.equal(domMap.get('boot-state').classList.contains('hidden'), false);
      renderer.renderAll();
      assert.equal(domMap.get('boot-state').classList.contains('hidden'), true);
      assert.equal(domMap.get('overview-view').classList.contains('hidden'), false);
    } finally {
      globalThis.document = prevDoc;
    }

    // 2. mobile-controller gates pre-boot rerenders and invokes onUnauthorized on 401 across submit/undo/openReport
    const prevWin = globalThis.window;
    globalThis.window = { innerWidth: 390, location: { href: 'http://127.0.0.1/', search: '' }, history: { replaceState: () => {} } };
    try {
      const store = createPanelStore({ isInHost: false });
      let renderCount = 0;
      let booted = false;
      const unauthCalls = [];
      const err401 = () => Object.assign(new Error('unauthorized'), { status: 401 });
      const ctrl = createMobileController({
        store,
        api: {
          submitDecision: async () => { throw err401(); },
          undoDecision: async () => { throw err401(); },
          fetchTextFile: async () => { throw err401(); },
          buildFileUrl: () => '/api/file?lead=fe&path=reports/T1.md',
        },
        getRenderer: () => ({
          renderAll: () => { renderCount += 1; },
          renderMobileView: () => { renderCount += 1; },
        }),
        popovers: { closeAllPopovers: () => {} },
        isInHost: false,
        localStorageRef: null,
        fetchDecisions: async () => {},
        fetchOverview: async () => {},
        isBooted: () => booted,
        onUnauthorized: (err) => unauthCalls.push(err.status),
      });

      // Before boot: switchLayoutMode must not render mobile view over #boot-state
      ctrl.switchLayoutMode('desktop');
      assert.equal(renderCount, 0);

      booted = true;
      await ctrl.submitDecision({ key: 'fe::P1', leadName: 'fe', decisionId: 'P1', title: 'T1' }, 'A');
      await ctrl.undoDecision({ key: 'fe::P1', deliveryId: 'd1', item: { leadName: 'fe', decisionId: 'P1' } });
      await ctrl.openReport({ leadName: 'fe', title: 'R1', reportFile: 'reports/T1.md', summaryFile: 'reports/T1.summary.md' });
      assert.deepEqual(unauthCalls, [401, 401, 401]);
    } finally {
      globalThis.window = prevWin;
    }
  });

  test('client-bundle.mjs compiles valid classic IIFE, fails closed on unsupported ESM, and invalidates mtime cache', async () => {
    const { mkdtempSync, rmSync, utimesSync, writeFileSync } = await import('node:fs');
    const { tmpdir } = await import('node:os');
    const { dirname, join, resolve } = await import('node:path');
    const { fileURLToPath } = await import('node:url');
    const vm = await import('node:vm');

    // 1. Real panel bundle parses cleanly as a classic vm.Script with zero top-level import/export
    const panelDir = resolve(dirname(fileURLToPath(import.meta.url)), '../plugins/dev-lead-panel/sidecars/panel');
    const bundled = buildClientBundle(panelDir);
    assert.ok(bundled.moduleIds.includes('app.js'));
    assert.ok(bundled.moduleIds.length >= 20);
    assert.doesNotThrow(() => new vm.Script(bundled.code, { filename: 'app.bundle.js' }));
    assert.ok(!/^\s*(?:import|export)\s/m.test(bundled.code), 'bundled classic script must not contain top-level import/export');

    // 2. Strings/template literals/comments/division operators & ASI + comments before export
    const safeRes = transformEsmModule(
      [
        '// export default ignored in comment',
        'export const MSG = "import foo from bar; export default 1;";',
        'export const TPL = `prefix ${1 + 2} export default 2`;',
        'export function ratio(a, b) { const x = a / b; return `${x} / ok`; }',
        'const noSemi1 = 1 // trailing single-line comment',
        'export function afterLineComment() { return noSemi1; }',
        'const noSemi2 = 2 /* multi-line',
        'comment */ export const AFTER_BLOCK_COMMENT = noSemi2;',
      ].join('\n'),
      'safe.js',
      (s) => s,
    );
    assert.ok(safeRes.code.includes('"import foo from bar; export default 1;"'));
    assert.ok(safeRes.code.includes('`prefix ${1 + 2} export default 2`'));
    assert.ok(safeRes.code.includes('exports.ratio = ratio;'));
    assert.ok(safeRes.code.includes('exports.afterLineComment = afterLineComment;'));
    assert.ok(safeRes.code.includes('exports.AFTER_BLOCK_COMMENT = AFTER_BLOCK_COMMENT;'));
    assert.doesNotThrow(() => new vm.Script(`(function(exports){${safeRes.code}})({});`));

    // 3. Unsupported ESM syntax fails closed with clear Error
    for (const badSrc of [
      'export default function foo() {}',
      'import * as ns from "./a.js";',
      'export * from "./a.js";',
      'import foo from "./a.js";',
      'function f() { return import("./a.js"); }',
      'const u = import.meta.url;',
    ]) {
      assert.throws(() => transformEsmModule(badSrc, 'bad.js', (s) => s), /Unsupported ESM syntax/);
    }

    // 4. Cache invalidates automatically when source file changes / mtime bumps
    const tmp = mkdtempSync(join(tmpdir(), 'dev-lead-bundler-cache-'));
    try {
      const depPath = join(tmp, 'dep.js');
      const entryPath = join(tmp, 'app.js');
      writeFileSync(depPath, 'export const VAL = "v1";\n', 'utf-8');
      writeFileSync(entryPath, 'import { VAL } from "./dep.js";\nglobalThis.__OUT = VAL;\n', 'utf-8');
      const bundler = createClientBundler(tmp);
      const first = bundler.getBundle();
      assert.ok(first.includes('"v1"'));
      writeFileSync(depPath, 'export const VAL = "v2-updated";\n', 'utf-8');
      const future = new Date(Date.now() + 5000);
      utimesSync(depPath, future, future);
      const second = bundler.getBundle();
      assert.ok(second.includes('"v2-updated"'));
      const ctx = vm.createContext({});
      vm.runInContext(second, ctx);
      assert.equal(ctx.__OUT, 'v2-updated');
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }

    // 5. Router /app.bundle.js fails cleanly with sanitized 500 (no ERR_HTTP_HEADERS_SENT, no path/source leak)
    const badPanelDir = mkdtempSync(join(tmpdir(), 'dev-lead-bad-bundle-secret-path-'));
    const origConsoleError = console.error;
    console.error = () => {};
    try {
      writeFileSync(join(badPanelDir, 'app.js'), 'export default function secretLeakSnippet() {}\n', 'utf-8');
      const handler = createRequestHandler({
        panelDir: badPanelDir,
        devLeadHome: badPanelDir,
        uiToken: 'tok',
        serviceName: 'test',
        serviceVersion: '0.0.1',
        bindHost: '127.0.0.1',
        startTime: Date.now(),
        preloadJs: '',
        kernelClient: {},
        revWatcher: null,
        sseHub: { broadcast: () => {}, addClient: () => {} },
        getActualPort: () => 8080,
        getPanelUrl: () => 'http://127.0.0.1:8080',
        restartDelayMs: 100,
        supervised: false,
      });
      let status = 0;
      let writeHeadCalls = 0;
      let rawBody = '';
      await handler(
        { method: 'GET', url: '/app.bundle.js', headers: {} },
        {
          writeHead: (code) => { status = code; writeHeadCalls += 1; },
          end: (chunk) => { rawBody += String(chunk || ''); },
        },
      );
      assert.equal(writeHeadCalls, 1, 'must not call writeHead twice / trigger ERR_HTTP_HEADERS_SENT');
      assert.equal(status, 500);
      assert.deepEqual(JSON.parse(rawBody), { ok: false, error: 'Client bundle unavailable' });
      assert.ok(!rawBody.includes('secret-path'));
      assert.ok(!rawBody.includes('secretLeakSnippet'));
    } finally {
      console.error = origConsoleError;
      rmSync(badPanelDir, { recursive: true, force: true });
    }
  });
});

describe('T19 visual contrast & body readability guardrails', () => {
  function hexToRgb(hex) {
    const clean = hex.replace('#', '');
    return [0, 2, 4].map((i) => parseInt(clean.slice(i, i + 2), 16));
  }

  function relLuminance([r, g, b]) {
    const lin = (v) => {
      const s = v / 255;
      return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
    };
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
  }

  function contrastRatio(fgHex, bgHex) {
    const l1 = relLuminance(hexToRgb(fgHex));
    const l2 = relLuminance(hexToRgb(bgHex));
    return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
  }

  function parseThemeVars(block) {
    const vars = {};
    for (const m of block.matchAll(/(--[a-z0-9-]+)\s*:\s*([^;]+);/gi)) {
      const hex = m[2].match(/#[0-9a-f]{6}/i);
      vars[m[1]] = hex ? hex[0].toLowerCase() : m[2].trim();
    }
    return vars;
  }

  test('tokens.css defines high-contrast Dark & Light foreground tiers meeting WCAG thresholds', async () => {
    const { readFileSync } = await import('node:fs');
    const tokensCss = readFileSync(new URL('../plugins/dev-lead-panel/sidecars/panel/styles/tokens.css', import.meta.url), 'utf-8');
    const darkMatch = tokensCss.match(/:root\s*\{([\s\S]*?)\}/);
    const lightMatch = tokensCss.match(/:root\[data-theme="light"\]\s*\{([\s\S]*?)\}/);
    assert.ok(darkMatch && lightMatch, 'tokens.css must define :root and :root[data-theme="light"]');

    const dark = parseThemeVars(darkMatch[1]);
    const light = parseThemeVars(lightMatch[1]);

    for (const key of ['--fg', '--fg-body', '--fg-secondary', '--fg-muted', '--bg', '--surface', '--surface-elevated']) {
      assert.match(dark[key] || '', /^#[0-9a-f]{6}$/, `dark ${key} must resolve to hex`);
      assert.match(light[key] || '', /^#[0-9a-f]{6}$/, `light ${key} must resolve to hex`);
    }

    // Dark mode against both Antigravity near-black host (#0a0a0c) and default --bg / --surface
    for (const bg of ['#0a0a0c', dark['--bg'], dark['--surface']]) {
      assert.ok(contrastRatio(dark['--fg-body'], bg) >= 11, `dark --fg-body contrast on ${bg} must be >= 11`);
      assert.ok(contrastRatio(dark['--fg-secondary'], bg) >= 8, `dark --fg-secondary contrast on ${bg} must be >= 8`);
      assert.ok(contrastRatio(dark['--fg-muted'], bg) >= 7, `dark --fg-muted contrast on ${bg} must be >= 7`);
    }

    // Light mode against --bg and --surface
    for (const bg of [light['--bg'], light['--surface']]) {
      assert.ok(contrastRatio(light['--fg-body'], bg) >= 11, `light --fg-body contrast on ${bg} must be >= 11`);
      assert.ok(contrastRatio(light['--fg-secondary'], bg) >= 8, `light --fg-secondary contrast on ${bg} must be >= 8`);
      assert.ok(contrastRatio(light['--fg-muted'], bg) >= 5.5, `light --fg-muted contrast on ${bg} must be >= 5.5`);
    }
  });

  test('core reading surfaces bind --fg-body and placeholder avoids browser dimming', async () => {
    const { readFileSync } = await import('node:fs');
    const readCss = (name) => readFileSync(new URL(`../plugins/dev-lead-panel/sidecars/panel/styles/${name}`, import.meta.url), 'utf-8');

    const decisionCss = readCss('decision.css');
    const composerCss = readCss('composer.css');
    const overviewDetailsCss = readCss('overview-details.css');
    const quicklookCss = readCss('quicklook.css');
    const mobileCss = readCss('mobile.css');

    assert.match(decisionCss, /\.decision-body\s*\{[^}]*color:\s*var\(--fg-body\)/);
    assert.match(decisionCss, /\.decision-body\s*\{[^}]*font-size:\s*14px/);
    assert.match(composerCss, /\.option-select-btn\s*\{[^}]*color:\s*var\(--fg-body\)/);
    assert.match(composerCss, /\.composer-input::placeholder\s*\{[^}]*opacity:\s*1/);
    assert.match(overviewDetailsCss, /\.ov-summary-preview\s*\{[^}]*color:\s*var\(--fg-body\)/);
    assert.match(quicklookCss, /\.md-view\s*\{[^}]*color:\s*var\(--fg-body\)/);
    assert.match(mobileCss, /\.mobile-card-brief\s*\{[^}]*color:\s*var\(--fg-body\)/);
  });
});

describe('T20 overview & mobile shortTitle + cleanPreview rendering', () => {
  function createRichElement(tag = 'div', initialClasses = []) {
    const cls = new Set(initialClasses);
    const attrs = new Map();
    const listeners = new Map();
    const el = {
      tagName: tag.toUpperCase(),
      id: '',
      _className: [...cls].join(' '),
      get className() {
        return this._className;
      },
      set className(val) {
        this._className = String(val || '');
        cls.clear();
        for (const c of this._className.split(/\s+/).filter(Boolean)) cls.add(c);
      },
      textContent: '',
      innerHTML: '',
      title: '',
      type: '',
      open: false,
      scrollTop: 0,
      dataset: {},
      style: {},
      children: [],
      get childElementCount() {
        return this.children.length;
      },
      classList: {
        add: (...xs) => {
          xs.forEach((x) => cls.add(x));
          el._className = [...cls].join(' ');
        },
        remove: (...xs) => {
          xs.forEach((x) => cls.delete(x));
          el._className = [...cls].join(' ');
        },
        contains: (x) => cls.has(x),
        toggle: (x, force) => {
          if (force === undefined) (cls.has(x) ? cls.delete(x) : cls.add(x));
          else if (force) cls.add(x);
          else cls.delete(x);
          el._className = [...cls].join(' ');
        },
      },
      setAttribute: (k, v) => attrs.set(k, String(v)),
      getAttribute: (k) => attrs.get(k) ?? null,
      addEventListener: (ev, fn) => {
        if (!listeners.has(ev)) listeners.set(ev, []);
        listeners.get(ev).push(fn);
      },
      click: () => {
        for (const fn of listeners.get('click') || []) fn();
      },
      appendChild: (child) => {
        el.children.push(child);
        return child;
      },
      append: (...nodes) => {
        for (const n of nodes) el.children.push(n);
      },
      querySelector: () => null,
      querySelectorAll: () => [],
    };
    return el;
  }

  function walkElements(root, predicate, out = []) {
    if (!root || typeof root !== 'object') return out;
    if (predicate(root)) out.push(root);
    for (const c of root.children || []) walkElements(c, predicate, out);
    return out;
  }

  test('stripMarkdownInline removes raw Markdown syntax while preserving identifier underscores', () => {
    assert.equal(
      stripMarkdownInline('- **来源**：内部自建单 `3fa503a016` 见 [详报](reports/T17.md)'),
      '来源：内部自建单 3fa503a016 见 详报',
    );
    assert.equal(
      stripMarkdownInline('1. __核查__ `feature/agent_sdk_v2` 与 ~~旧项~~'),
      '核查 feature/agent_sdk_v2 与 旧项',
    );
    assert.equal(stripMarkdownInline('### > 标题'), '标题');
    assert.equal(stripMarkdownInline(''), '');
  });

  test('renderOverview renders unified task checklist with status pills, expandable details, report pills, and collapsed orphans', () => {
    const domIds = [
      'app', 'boot-state', 'scope-label', 'scope-update-dot', 'scope-btn', 'tab-triage', 'tab-overview',
      'triage-tab-badge', 'overview-tab-badge', 'overview-alert-dot', 'topbar-plugin-badges',
      'inflight-anchor', 'inflight-count', 'inflight-popover', 'plugin-drawer-wrap', 'undo-bar',
      'error-bar', 'info-bar', 'toast-stack', 'queue-rail', 'queue-rail-count', 'queue-rail-list',
      'queue-strip', 'queue-pos', 'queue-progress-fill', 'btn-prev', 'btn-next', 'workspace',
      'triage-view', 'overview-view', 'overview-meta', 'overview-health-summary', 'overview-scroll',
      'empty-state', 'empty-title', 'empty-sub', 'empty-actions', 'mobile-view', 'wide-quicklook',
    ];
    const domMap = new Map(domIds.map((id) => [id, createRichElement('div')]));
    const openedReports = [];
    const prevDoc = globalThis.document;
    const prevRaf = globalThis.requestAnimationFrame;
    const prevCaf = globalThis.cancelAnimationFrame;
    globalThis.document = { title: '', createElement: (tag) => createRichElement(tag) };
    globalThis.requestAnimationFrame = () => 1;
    globalThis.cancelAnimationFrame = () => {};
    try {
      const store = createPanelStore({ isInHost: false });
      store.setViewMode('overview');
      const now = Date.now();
      store.applyServerOverview({
        ok: true,
        totalInProgress: 3,
        totalMonitors: 0,
        instances: [
          {
            name: 'dev-lead-core',
            role: 'lead',
            completedTaskCount: 12,
            tasks: [
              {
                id: 't-ready',
                taskId: 'T17',
                title: '侧栏面板白屏修复',
                fullTitle: '排查并修复 Dev Lead 侧栏面板主体白屏问题',
                state: 'working',
                stateLabel: '进行中',
                stateTone: 'active',
                stateNote: '',
                version: 2,
                pendingDecisionId: null,
                signals: { hasFreshSummary: true, blockingDeps: [], isStalled: false, runHealth: 'observed_running', readySummaryFile: 'reports/T17-review.summary.md' },
                badges: [{ kind: 'ready_to_collect', label: '待核收', tone: 'ready' }],
                displayStatus: 'working',
                displayStatusLabel: '进行中',
                displayStatusTone: 'active',
                displayStatusDetail: '待核收',
                status: 'active',
                lifecycleState: 'running',
                updatedAtMs: now - 60_000,
                completedAtMs: null,
                modelTier: null,
                sublines: ['经典脚本打包已完成'],
                summaryFile: 'reports/T17-review.summary.md',
                latestSummary: {
                  file: 'T17-review.summary.md',
                  reportFile: 'reports/T17-review.md',
                  preview: '- **审查**：全部单测通过 `TEST_VERIFIED`',
                  cleanPreview: '审查：全部单测通过 TEST_VERIFIED',
                  mtimeMs: now - 60_000,
                },
                reports: [
                  {
                    file: 'T17-review.summary.md',
                    reportFile: 'reports/T17-review.md',
                    preview: '- **审查**：全部单测通过',
                    cleanPreview: '审查：全部单测通过',
                    mtimeMs: now - 60_000,
                  },
                  {
                    file: 'T17-fix.summary.md',
                    reportFile: 'reports/T17-fix.md',
                    preview: '- **改动**：补齐经典脚本打包',
                    cleanPreview: '改动：补齐经典脚本打包',
                    mtimeMs: now - 120_000,
                  },
                ],
              },
              {
                id: 't-prog',
                taskId: 'T21',
                title: '总览重构为任务状态清单',
                fullTitle: null,
                state: 'needs_you',
                stateLabel: '待拍板',
                stateTone: 'amber',
                stateNote: '',
                version: 3,
                pendingDecisionId: 'P1',
                signals: { hasFreshSummary: false, blockingDeps: [], isStalled: false, runHealth: 'idle' },
                badges: [{ kind: 'pending_decision', label: '拍板 P1', tone: 'amber' }],
                displayStatus: 'needs_you',
                displayStatusLabel: '待拍板',
                displayStatusTone: 'amber',
                displayStatusDetail: '拍板 P1',
                status: 'active',
                lifecycleState: 'waiting_decision',
                updatedAtMs: now - 120_000,
                completedAtMs: null,
                modelTier: 'flash',
                sublines: [],
                summaryFile: null,
                latestSummary: null,
                reports: [],
              },
              {
                id: 't-todo',
                taskId: 'T22',
                title: '清理旧版配置迁移',
                fullTitle: null,
                state: 'planned',
                stateLabel: '待办',
                stateTone: 'muted',
                stateNote: '',
                version: 1,
                pendingDecisionId: null,
                signals: { hasFreshSummary: false, blockingDeps: [], isStalled: false, runHealth: 'idle' },
                badges: [],
                displayStatus: 'planned',
                displayStatusLabel: '待办',
                displayStatusTone: 'muted',
                displayStatusDetail: '',
                status: 'active',
                lifecycleState: 'queued',
                updatedAtMs: now - 180_000,
                completedAtMs: null,
                modelTier: null,
                sublines: [],
                summaryFile: null,
                latestSummary: null,
                reports: [],
              },
              {
                id: 't-done',
                taskId: 'T18',
                title: '企微群聊自动回传原群',
                fullTitle: null,
                state: 'done',
                stateLabel: '已完成',
                stateTone: 'done',
                stateNote: '',
                version: 2,
                pendingDecisionId: null,
                signals: {},
                badges: [],
                displayStatus: 'done',
                displayStatusLabel: '已完成',
                displayStatusTone: 'done',
                displayStatusDetail: '',
                status: 'done',
                lifecycleState: 'delivered',
                updatedAtMs: now - 300_000,
                completedAtMs: now - 300_000,
                modelTier: null,
                sublines: [],
                summaryFile: 'reports/T18.summary.md',
                latestSummary: {
                  file: 'T18.summary.md',
                  reportFile: 'reports/T18.md',
                  preview: '- 群聊原群回传已上线',
                  cleanPreview: '群聊原群回传已上线',
                  mtimeMs: now - 300_000,
                },
                reports: [
                  {
                    file: 'T18.summary.md',
                    reportFile: 'reports/T18.md',
                    preview: '- 群聊原群回传已上线',
                    cleanPreview: '群聊原群回传已上线',
                    mtimeMs: now - 300_000,
                  },
                ],
              },
            ],
            orphanSummaries: [
              {
                file: 'T99-orphan.summary.md',
                mtimeMs: now - 90_000,
                preview: '- **独立报告**：`code_block` [详情](https://example.com)',
                cleanPreview: '独立报告：code_block 详情',
                shortTitle: '',
                taskCode: null,
                taskTitle: '独立巡检报告',
                reportFile: 'reports/T99-orphan.md',
              },
            ],
            health: { readyToCollectCount: 1, stalledCount: 0, nextReadyCount: 0, needsAttention: true },
          },
        ],
      });

      const renderer = createRenderer({
        $: (id) => domMap.get(id) || null,
        store,
        api: {},
        isInHost: false,
        callbacks: {
          onClosePreviewSilent: () => {},
          onOpenOverviewReport: (payload) => openedReports.push(payload),
          onToggleTask: (key) => { store.toggleTaskExpanded(key); renderer.renderOverview(); },
          onToggleOrphans: (lead) => { store.toggleOrphansExpanded(lead); renderer.renderOverview(); },
          onToggleSummary: (key) => { store.toggleSummaryExpanded(key); renderer.renderOverview(); },
          onToggleEvents: () => {},
          onJumpToInstanceTriage: () => {},
          onFocusConversation: () => {},
        },
      });
      renderer.renderOverview();

      const scrollEl = domMap.get('overview-scroll');

      // P2-1: Topbar overview-meta uses 在途 (not 处理中) so total active count never conflicts with 6-state 处理中
      assert.equal(domMap.get('overview-meta').textContent, '3 在途 · 12 已完成');

      // Section header shows unified 任务 + authoritative 6-state non-zero counts
      const secCounts = walkElements(scrollEl, (el) => el.classList.contains('ov-section-counts'));
      assert.equal(secCounts.length, 1);
      assert.equal(secCounts[0].textContent, '1 待拍板 · 1 进行中 · 1 待办 · 12 已完成');

      // Active vs done divider rendered between active tasks and completed tasks
      const dividers = walkElements(scrollEl, (el) => el.classList.contains('ov-task-divider'));
      assert.equal(dividers.length, 1);

      const taskRows = walkElements(scrollEl, (el) => el.classList.contains('ov-task-row'));
      assert.equal(taskRows.length, 4);
      assert.equal(taskRows[0].dataset.state, 'working');
      assert.equal(taskRows[1].dataset.state, 'needs_you');
      assert.equal(taskRows[2].dataset.state, 'planned');
      assert.equal(taskRows[3].dataset.state, 'done');
      assert.equal(taskRows[3].classList.contains('is-done'), true);

      // Verify 6-state pills, light badges & titles rendered cleanly
      const t17Toggle = walkElements(taskRows[0], (el) => el.classList.contains('ov-task-toggle'))[0];
      assert.ok(t17Toggle.innerHTML.includes('class="ov-status-pill is-active">进行中</span>'));
      assert.ok(t17Toggle.innerHTML.includes('class="ov-task-title">侧栏面板白屏修复</span>'));
      assert.ok(t17Toggle.innerHTML.includes('class="ov-status-detail is-ready">待核收</span>'));

      const t21Toggle = walkElements(taskRows[1], (el) => el.classList.contains('ov-task-toggle'))[0];
      assert.ok(t21Toggle.innerHTML.includes('class="ov-status-pill is-amber">待拍板</span>'));
      assert.ok(t21Toggle.innerHTML.includes('class="ov-status-detail is-amber">拍板 P1</span>'));
      assert.ok(t21Toggle.innerHTML.includes('ov-tag-flash'));

      // Primary report button opens summary for ready_to_collect and full report for done task
      const reportBtns = walkElements(scrollEl, (el) => el.classList.contains('ov-task-report-btn'));
      assert.equal(reportBtns.length, 2);
      assert.equal(reportBtns[0].textContent, '看简报');
      assert.equal(reportBtns[1].textContent, '看详报');
      reportBtns[0].click();
      assert.equal(openedReports[0].reportPath, 'reports/T17-review.summary.md');
      reportBtns[1].click();
      assert.equal(openedReports[1].reportPath, 'reports/T18.md');

      // Click T17 row to expand details: fullTitle, sublines, plain-text summary (no raw Markdown **/`), and 2 report pills
      t17Toggle.click();
      const details = walkElements(scrollEl, (el) => el.classList.contains('ov-task-details'));
      assert.equal(details.length, 1);
      const fullEl = walkElements(details[0], (el) => el.classList.contains('ov-task-detail-full'))[0];
      assert.equal(fullEl.textContent, '排查并修复 Dev Lead 侧栏面板主体白屏问题');
      const sumEl = walkElements(details[0], (el) => el.classList.contains('ov-task-detail-summary'))[0];
      assert.equal(sumEl.textContent, '审查：全部单测通过 TEST_VERIFIED');
      assert.ok(!sumEl.textContent.includes('**'));
      const repPills = walkElements(details[0], (el) => el.classList.contains('ov-task-report-pill'));
      assert.equal(repPills.length, 2);
      assert.deepEqual(repPills.map((b) => b.textContent), ['T17-review', 'T17-fix']);
      repPills[1].click();
      assert.equal(openedReports[2].reportPath, 'reports/T17-fix.md');

      // Orphan reports are collapsed by default under `其他未归属报告 (1)`
      assert.equal(walkElements(scrollEl, (el) => el.classList.contains('ov-summary-toggle')).length, 0);
      const orphanToggle = walkElements(scrollEl, (el) => el.classList.contains('ov-orphans-toggle'))[0];
      assert.ok(orphanToggle.innerHTML.includes('其他未归属报告'));
      assert.ok(orphanToggle.innerHTML.includes('(1)'));
      orphanToggle.click();

      const expandedOrphans = walkElements(scrollEl, (el) => el.classList.contains('ov-summary-toggle'));
      assert.equal(expandedOrphans.length, 1);
      assert.ok(expandedOrphans[0].innerHTML.includes('class="ov-summary-title">独立巡检报告</span>'));
      assert.ok(expandedOrphans[0].innerHTML.includes('class="ov-summary-teaser">独立报告：code_block 详情</span>'));
    } finally {
      globalThis.document = prevDoc;
      globalThis.requestAnimationFrame = prevRaf;
      globalThis.cancelAnimationFrame = prevCaf;
    }
  });

  test('renderOverview consumes server 6-state directly (no legacy normalizeLegacyTasks) and renderDecisionLetter shows bound task tag', () => {
    const domIds = [
      'app', 'boot-state', 'scope-label', 'scope-update-dot', 'scope-btn', 'tab-triage', 'tab-overview',
      'triage-tab-badge', 'overview-tab-badge', 'overview-alert-dot', 'topbar-plugin-badges',
      'inflight-anchor', 'inflight-count', 'inflight-popover', 'plugin-drawer-wrap', 'undo-bar',
      'error-bar', 'info-bar', 'toast-stack', 'queue-rail', 'queue-rail-count', 'queue-rail-list',
      'queue-strip', 'queue-pos', 'queue-progress-fill', 'btn-prev', 'btn-next', 'workspace',
      'triage-view', 'overview-view', 'overview-meta', 'overview-health-summary', 'overview-scroll',
      'empty-state', 'empty-title', 'empty-sub', 'empty-actions', 'mobile-view', 'wide-quicklook',
      'meta-lead', 'meta-harness-slot', 'meta-task-slot', 'meta-sep', 'meta-issue-slot', 'meta-wait',
      'decision-plugin-meta', 'decision-title', 'decision-body-wrap', 'decision-body', 'btn-expand',
      'evidence-row', 'option-row', 'composer-input', 'btn-send',
    ];
    const domMap = new Map(domIds.map((id) => [id, createRichElement('div')]));
    const prevDoc = globalThis.document;
    const prevRaf = globalThis.requestAnimationFrame;
    const prevCaf = globalThis.cancelAnimationFrame;
    globalThis.document = { title: '', createElement: (tag) => createRichElement(tag) };
    globalThis.requestAnimationFrame = () => 1;
    globalThis.cancelAnimationFrame = () => {};
    try {
      const store = createPanelStore({ isInHost: false });
      store.setViewMode('overview');
      store.applyServerOverview({
        ok: true,
        totalInProgress: 4,
        totalMonitors: 0,
        instances: [
          {
            name: 'six-state-lead',
            tasks: [
              { id: 't1', taskId: 'T1', title: '待拍板任务', state: 'needs_you', stateLabel: '待拍板', stateTone: 'amber', badges: [{ kind: 'pending_decision', label: '拍板 P3', tone: 'amber' }], updatedAtMs: Date.now(), reports: [] },
              { id: 't2', taskId: 'T2', title: '连败进行中任务', state: 'working', stateLabel: '进行中', stateTone: 'active', badges: [{ kind: 'consecutive_errors', label: '连败 3 次', tone: 'danger' }, { kind: 'ready_to_collect', label: '待核收', tone: 'ready' }], updatedAtMs: Date.now(), reports: [] },
              { id: 't3', taskId: 'T3', title: '等待外部回复', state: 'waiting', stateLabel: '等待中', stateTone: 'amber', stateNote: '等企微审批', badges: [{ kind: 'state_note', label: '等企微审批', tone: 'amber' }], updatedAtMs: Date.now(), reports: [] },
              { id: 't4', taskId: 'T4', title: '排期任务', state: 'planned', stateLabel: '待办', stateTone: 'muted', badges: [{ kind: 'next_ready', label: '可启动', tone: 'accent' }], updatedAtMs: Date.now(), reports: [] },
              { id: 't5', taskId: 'T5', title: '已取消任务', state: 'canceled', stateLabel: '已取消', stateTone: 'muted', updatedAtMs: Date.now(), reports: [] },
              {
                id: 't-one-rep', taskId: 'T50', title: '仅 1 份报告无摘要不渲染空展开盒', fullTitle: null,
                state: 'done', stateLabel: '已完成', stateTone: 'done', updatedAtMs: Date.now(),
                sublines: [], latestSummary: null, reports: [{ file: 'T50.summary.md', reportFile: 'reports/T50.md' }],
              },
            ],
            orphanSummaries: [],
            health: { readyToCollectCount: 1, stalledCount: 0, nextReadyCount: 1, needsAttention: true },
          },
        ],
      });
      const renderer = createRenderer({
        $: (id) => domMap.get(id) || null,
        store,
        api: {},
        isInHost: false,
        callbacks: { onClosePreviewSilent: () => {} },
      });
      renderer.renderOverview();
      const rows = walkElements(domMap.get('overview-scroll'), (el) => el.classList.contains('ov-task-row'));
      assert.equal(rows.length, 6);
      assert.ok(rows[0].children[0].children[0].innerHTML.includes('is-amber">待拍板</span>'));
      assert.ok(rows[1].children[0].children[0].innerHTML.includes('is-active">进行中</span>'));
      assert.ok(rows[1].children[0].children[0].innerHTML.includes('is-danger">连败 3 次</span>'));
      assert.ok(rows[1].children[0].children[0].innerHTML.includes('is-ready">待核收</span>'));
      assert.ok(rows[2].children[0].children[0].innerHTML.includes('is-amber">等待中</span>'));
      assert.ok(rows[2].children[0].children[0].innerHTML.includes('等企微审批'));
      assert.ok(rows[3].children[0].children[0].innerHTML.includes('is-muted">待办</span>'));
      assert.ok(rows[3].children[0].children[0].innerHTML.includes('可启动'));
      assert.ok(rows[4].children[0].children[0].innerHTML.includes('is-muted">已取消</span>'));
      assert.equal(rows[5].children[0].children[0].classList.contains('is-static'), true);

      // Decision card shows bound task tag when taskId is non-empty, hides when standalone
      renderer.renderDecisionLetter({
        key: 'six-state-lead::P3', leadName: 'six-state-lead', decisionId: 'P3',
        taskId: 't1', taskCode: 'T1', taskTitle: '待拍板任务',
        title: '是否上线新状态机？', body: '已过全量回归测试，确认发布窗口',
        sinceMs: Date.now() - 60_000, options: [{ key: 'A', label: '立即发布', recommended: true }, { key: 'B', label: '暂缓' }],
        evidences: [],
      });
      const taskSlot = domMap.get('meta-task-slot');
      assert.equal(taskSlot.classList.contains('hidden'), false);
      assert.equal(taskSlot.textContent, 'T1 · 待拍板任务');

      renderer.renderDecisionLetter({
        key: 'six-state-lead::P4', leadName: 'six-state-lead', decisionId: 'P4',
        taskId: '', taskCode: '', taskTitle: '',
        title: '全局架构方向确认', body: '不绑具体任务的独立全局拍板',
        sinceMs: Date.now() - 60_000, options: [{ key: 'A', label: '方案 A', recommended: true }, { key: 'B', label: '方案 B' }],
        evidences: [],
      });
      assert.equal(taskSlot.classList.contains('hidden'), true);
      assert.equal(taskSlot.textContent, '');
    } finally {
      globalThis.document = prevDoc;
      globalThis.requestAnimationFrame = prevRaf;
      globalThis.cancelAnimationFrame = prevCaf;
    }
  });

  test('renderMobileView prioritizes shortTitle in exception, review, and Zone-4 task rows', () => {
    const mobileRoot = createRichElement('div');
    const prevDoc = globalThis.document;
    const prevRaf = globalThis.requestAnimationFrame;
    const prevCaf = globalThis.cancelAnimationFrame;
    globalThis.document = { title: '', createElement: (tag) => createRichElement(tag) };
    globalThis.requestAnimationFrame = () => 1;
    globalThis.cancelAnimationFrame = () => {};
    try {
      const store = createPanelStore({ isInHost: false });
      store.applyServerOverview({
        ok: true,
        instances: [
          {
            name: 'core',
            inProgress: [
              {
                id: 't-1',
                code: 'T17',
                title: '排查并修复 Dev Lead 侧栏面板主体白屏问题',
                shortTitle: '侧栏面板白屏',
                lifecycleState: 'awaiting_review',
                healthStatus: 'ready_to_collect',
                verificationLevel: 'TEST_VERIFIED',
                readySummaryFile: 'reports/T17.summary.md',
              },
              {
                id: 't-2',
                code: 'T18',
                title: '超时任务',
                shortTitle: '超时任务',
                lifecycleState: 'failed',
                healthStatus: 'stalled',
                lastError: 'boom',
              },
            ],
          },
        ],
      });
      const renderer = createRenderer({
        $: (id) => (id === 'mobile-view' ? mobileRoot : createRichElement('div')),
        store,
        api: {},
        isInHost: false,
        callbacks: {
          onSwitchLayoutMode: () => {},
          onMobileOpenReport: () => {},
          onMobileSubmitDecision: () => {},
          onMobileUndoDecision: () => {},
          onMobileRetryReceipt: () => {},
        },
      });
      renderer.renderMobileView();

      const reviewCards = walkElements(mobileRoot, (el) => el.classList.contains('is-ready'));
      assert.equal(reviewCards.length, 1);
      assert.ok(reviewCards[0].innerHTML.includes('class="mobile-card-question">侧栏面板白屏</div>'));
      assert.ok(reviewCards[0].innerHTML.includes('class="mobile-task-full">排查并修复 Dev Lead 侧栏面板主体白屏问题</div>'));

      const excCards = walkElements(mobileRoot, (el) => el.classList.contains('is-danger') && el.tagName === 'ARTICLE');
      assert.equal(excCards.length, 1);
      assert.ok(excCards[0].innerHTML.includes('class="mobile-card-question">超时任务</div>'));
      assert.ok(!excCards[0].innerHTML.includes('mobile-task-full'));

      const miniRows = walkElements(mobileRoot, (el) => el.classList.contains('mobile-mini-task-row'));
      assert.equal(miniRows.length, 2);
      assert.ok(miniRows[0].innerHTML.includes('T17 · 侧栏面板白屏'));
    } finally {
      globalThis.document = prevDoc;
      globalThis.requestAnimationFrame = prevRaf;
      globalThis.cancelAnimationFrame = prevCaf;
    }
  });

  test('narrow-sidebar CSS guards prevent summary horizontal overflow and XSS payloads in shortTitle/cleanPreview are escaped', async () => {
    const { readFileSync } = await import('node:fs');
    const detailsCss = readFileSync(
      new URL('../plugins/dev-lead-panel/sidecars/panel/styles/overview-details.css', import.meta.url),
      'utf-8',
    );
    assert.match(detailsCss, /\.ov-status-detail\s*\{[^}]*max-width:\s*100%/);
    assert.match(detailsCss, /\.ov-status-detail\s*\{[^}]*text-overflow:\s*ellipsis/);
    assert.match(detailsCss, /\.ov-summary-toggle\s*\{[^}]*overflow:\s*hidden/);
    assert.match(detailsCss, /\.ov-summary-name\.has-title\s*\{[^}]*text-overflow:\s*ellipsis/);
    assert.match(detailsCss, /\.ov-summary-title\s*\{[^}]*flex:\s*0 1 auto/);
    assert.match(detailsCss, /\.ov-summary-title\s*\{[^}]*min-width:\s*0/);

    const domIds = [
      'app', 'boot-state', 'scope-label', 'scope-update-dot', 'scope-btn', 'tab-triage', 'tab-overview',
      'triage-tab-badge', 'overview-tab-badge', 'overview-alert-dot', 'topbar-plugin-badges',
      'inflight-anchor', 'inflight-count', 'inflight-popover', 'plugin-drawer-wrap', 'undo-bar',
      'error-bar', 'info-bar', 'toast-stack', 'queue-rail', 'queue-rail-count', 'queue-rail-list',
      'queue-strip', 'queue-pos', 'queue-progress-fill', 'btn-prev', 'btn-next', 'workspace',
      'triage-view', 'overview-view', 'overview-meta', 'overview-health-summary', 'overview-scroll',
      'empty-state', 'empty-title', 'empty-sub', 'empty-actions', 'mobile-view', 'wide-quicklook',
    ];
    const domMap = new Map(domIds.map((id) => [id, createRichElement('div')]));
    const prevDoc = globalThis.document;
    const prevRaf = globalThis.requestAnimationFrame;
    const prevCaf = globalThis.cancelAnimationFrame;
    globalThis.document = { title: '', createElement: (tag) => createRichElement(tag) };
    globalThis.requestAnimationFrame = () => 1;
    globalThis.cancelAnimationFrame = () => {};
    try {
      const store = createPanelStore({ isInHost: false });
      store.setViewMode('overview');
      store.toggleOrphansExpanded('xss-lead');
      store.applyServerOverview({
        ok: true,
        instances: [
          {
            name: 'xss-lead',
            tasks: [
              {
                id: 't-xss',
                taskId: 'T9',
                title: '<img src=x onerror=alert(9)>',
                fullTitle: null,
                displayStatus: 'needs_attention',
                displayStatusLabel: '待确认',
                displayStatusTone: 'amber',
                displayStatusDetail: '<svg onload=alert(3)>',
                status: 'active',
                lifecycleState: 'waiting_decision',
                updatedAtMs: Date.now(),
                reports: [],
              },
            ],
            orphanSummaries: [
              {
                file: 'T9-xss.summary.md',
                mtimeMs: Date.now(),
                shortTitle: '<img src=x onerror=alert(1)>',
                cleanPreview: '<script>alert(2)</script>',
                preview: '<script>alert(2)</script>',
                reportFile: null,
              },
            ],
            health: { readyToCollectCount: 0, stalledCount: 0, nextReadyCount: 0, needsAttention: false },
          },
        ],
      });
      const renderer = createRenderer({
        $: (id) => domMap.get(id) || null,
        store,
        api: {},
        isInHost: false,
        callbacks: { onClosePreviewSilent: () => {}, onToggleSummary: () => {}, onToggleOrphans: () => {} },
      });
      renderer.renderOverview();
      const taskToggles = walkElements(domMap.get('overview-scroll'), (el) => el.classList.contains('ov-task-toggle'));
      assert.equal(taskToggles.length, 1);
      assert.ok(!taskToggles[0].innerHTML.includes('<img '));
      assert.ok(!taskToggles[0].innerHTML.includes('<svg '));
      assert.ok(taskToggles[0].innerHTML.includes('&lt;img src=x onerror=alert(9)&gt;'));
      assert.ok(taskToggles[0].innerHTML.includes('&lt;svg onload=alert(3)&gt;'));

      const toggles = walkElements(domMap.get('overview-scroll'), (el) => el.classList.contains('ov-summary-toggle'));
      assert.equal(toggles.length, 1);
      assert.ok(!toggles[0].innerHTML.includes('<img '));
      assert.ok(!toggles[0].innerHTML.includes('<script>'));
      assert.ok(toggles[0].innerHTML.includes('&lt;img src=x onerror=alert(1)&gt;'));
      assert.ok(toggles[0].innerHTML.includes('&lt;script&gt;alert(2)&lt;/script&gt;'));
    } finally {
      globalThis.document = prevDoc;
      globalThis.requestAnimationFrame = prevRaf;
      globalThis.cancelAnimationFrame = prevCaf;
    }
  });
});





