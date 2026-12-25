/**
 * Zero-dependency Node test suite for Watchdog health reconciliation & Audit Log:
 *  - plugins/dev-lead-panel/sidecars/panel/lib/domain/watchdog.mjs
 *  - plugins/dev-lead-panel/sidecars/panel/lib/infra/audit-log.mjs
 */

import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, statSync, utimesSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { describe, test } from 'node:test';

import { parseStateMarkdown } from '../plugins/dev-lead-panel/sidecars/panel/lib/domain/parser.mjs';
import {
  DEFAULT_STALL_THRESHOLD_MS,
  parseStartedMs,
  reconcileInstanceHealth,
  resolveStallThresholdMs,
} from '../plugins/dev-lead-panel/sidecars/panel/lib/domain/watchdog.mjs';
import {
  appendAuditEvent,
  readRecentAuditEvents,
  resolveAuditLogPath,
} from '../plugins/dev-lead-panel/sidecars/panel/lib/infra/audit-log.mjs';

function makeTmpDir(prefix = 'dev-lead-watchdog-test-') {
  return mkdtempSync(join(tmpdir(), prefix));
}

describe('watchdog.mjs — parseStartedMs & threshold resolution', () => {
  test('DEFAULT_STALL_THRESHOLD_MS is 25 minutes and supports DEV_LEAD_STALL_MINUTES override', () => {
    assert.equal(DEFAULT_STALL_THRESHOLD_MS, 25 * 60 * 1000);
    assert.equal(resolveStallThresholdMs(undefined, {}), 25 * 60 * 1000);
    assert.equal(resolveStallThresholdMs(undefined, { DEV_LEAD_STALL_MINUTES: '10' }), 10 * 60 * 1000);
    assert.equal(resolveStallThresholdMs(undefined, { DEV_LEAD_STALL_MINUTES: '1.5' }), 90 * 1000);
    assert.equal(resolveStallThresholdMs(42_000, { DEV_LEAD_STALL_MINUTES: '10' }), 42_000);
    // Invalid / non-positive env values safely fall back to default
    assert.equal(resolveStallThresholdMs(undefined, { DEV_LEAD_STALL_MINUTES: '0' }), 25 * 60 * 1000);
    assert.equal(resolveStallThresholdMs(undefined, { DEV_LEAD_STALL_MINUTES: '-5' }), 25 * 60 * 1000);
    assert.equal(resolveStallThresholdMs(undefined, { DEV_LEAD_STALL_MINUTES: 'not-a-number' }), 25 * 60 * 1000);
  });

  test('parseStartedMs parses full, short, ISO, fullwidth colon, and ignores non-boundary tokens', () => {
    const nowMs = new Date(2026, 11, 25, 10, 0, 0, 0).getTime();

    const full = parseStartedMs('- T4-1：实现 Watchdog `started:2026-12-25 09:20` | agent=abc', nowMs);
    assert.equal(full, new Date(2026, 11, 25, 9, 20, 0, 0).getTime());

    const bare = parseStartedMs('- T4-2：处理缓存 started:2026-12-25 09:45:30', nowMs);
    assert.equal(bare, new Date(2026, 11, 25, 9, 45, 30, 0).getTime());

    const fullwidth = parseStartedMs('- T4-3：核对日志 started：2026-12-25 08:15', nowMs);
    assert.equal(fullwidth, new Date(2026, 11, 25, 8, 15, 0, 0).getTime());

    const shortSameYear = parseStartedMs('- T4-4：短格式 `started:12-25 09:10`', nowMs);
    assert.equal(shortSameYear, new Date(2026, 11, 25, 9, 10, 0, 0).getTime());

    // Year rollover: on Jan 1, 2026, a "12-31 23:00" started token rolls back to 2025
    const janNowMs = new Date(2026, 0, 1, 1, 0, 0, 0).getTime();
    const shortPrevYear = parseStartedMs('- T4-5 `started:12-31 23:00`', janNowMs);
    assert.equal(shortPrevYear, new Date(2025, 11, 31, 23, 0, 0, 0).getTime());

    const isoUtc = parseStartedMs('- T4-6 `started:2026-12-25T01:30:00Z`', nowMs);
    assert.equal(isoUtc, Date.parse('2026-12-25T01:30:00Z'));

    // Word boundary guard: "restarted:" must not match
    assert.equal(parseStartedMs('- T4-7 restarted:2026-12-25 09:00', nowMs), null);
    assert.equal(parseStartedMs('', nowMs), null);
    assert.equal(parseStartedMs(null, nowMs), null);
  });
});

describe('watchdog.mjs — reconcileInstanceHealth', () => {
  test('classifies ready_to_collect (summaryPath & ID fallback), stalled (started & mtime), and active', () => {
    const nowMs = new Date(2026, 11, 25, 10, 0, 0, 0).getTime();
    const freshStateMtimeMs = nowMs - 5 * 60 * 1000; // 5m ago

    const res = reconcileInstanceHealth({
      leadName: 'core',
      stateMtimeMs: freshStateMtimeMs,
      nowMs,
      stallThresholdMs: 25 * 60 * 1000,
      inProgress: [
        {
          taskId: 'T4-1',
          title: '通过 summaryPath 命中已落盘简报',
          agentId: 'agent-ready-1',
          summaryPath: 'reports/T4-1.summary.md',
          raw: '- T4-1：通过 summaryPath 命中已落盘简报 | agent=agent-ready-1 | reports/T4-1.summary.md',
        },
        {
          taskId: 'T5-1',
          title: '无 summaryPath 但执行号命中简报',
          agentId: 'agent-ready-2',
          summaryPath: null,
          raw: '- T5-1：无 summaryPath 但执行号命中简报 | agent=agent-ready-2',
        },
        {
          taskId: 'T6-1',
          title: '显式 started 超时停滞（即使 state.md 刚改过）',
          agentId: 'agent-stalled-1',
          summaryPath: 'reports/T6-1.summary.md',
          raw: '- T6-1：显式 started 超时停滞 `started:2026-12-25 09:10` | agent=agent-stalled-1 | reports/T6-1.summary.md',
        },
        {
          taskId: 'T7-1',
          title: '正常进行中任务',
          agentId: 'agent-active-1',
          summaryPath: 'reports/T7-1.summary.md',
          raw: '- T7-1：正常进行中任务 `started:2026-12-25 09:50` | agent=agent-active-1 | reports/T7-1.summary.md',
        },
      ],
      summaryFiles: [
        { file: 'T4-1.summary.md', mtimeMs: nowMs - 2 * 60 * 1000 },
        { file: 'T5-1.summary.md', mtimeMs: nowMs - 1 * 60 * 1000 },
      ],
    });

    assert.equal(res.readyToCollectCount, 2);
    assert.equal(res.stalledCount, 1);
    assert.equal(res.activeCount, 1);
    assert.equal(res.needsAttention, true);
    assert.equal(res.alerts.length, 3);

    const byId = Object.fromEntries(res.tasks.map((t) => [t.taskId, t]));
    assert.equal(byId['T4-1'].healthStatus, 'ready_to_collect');
    assert.equal(byId['T4-1'].readySummaryFile, 'reports/T4-1.summary.md');

    assert.equal(byId['T5-1'].healthStatus, 'ready_to_collect');
    assert.equal(byId['T5-1'].readySummaryFile, 'reports/T5-1.summary.md');

    assert.equal(byId['T6-1'].healthStatus, 'stalled');
    assert.equal(byId['T6-1'].startedSource, 'explicit');
    assert.equal(byId['T6-1'].elapsedMs, 50 * 60 * 1000);
    assert.equal(byId['T6-1'].readySummaryFile, null);

    assert.equal(byId['T7-1'].healthStatus, 'active');
    assert.equal(byId['T7-1'].startedSource, 'explicit');
    assert.equal(byId['T7-1'].elapsedMs, 10 * 60 * 1000);
  });

  test('falls back to stateMtimeMs when started: is absent, and prevents prose ID false positives', () => {
    const nowMs = new Date(2026, 11, 25, 10, 0, 0, 0).getTime();
    const staleStateMtimeMs = nowMs - 40 * 60 * 1000; // 40m ago

    const res = reconcileInstanceHealth({
      leadName: 'core',
      stateMtimeMs: staleStateMtimeMs,
      nowMs,
      stallThresholdMs: 25 * 60 * 1000,
      inProgress: [
        {
          taskId: 'T4-2',
          title: '基于 T4-1 报告做二次复核',
          summaryPath: 'reports/T4-2.summary.md',
          raw: '- T4-2：基于 T4-1 报告做二次复核 | reports/T4-2.summary.md',
        },
        {
          taskId: 'T8-1',
          title: '显式 started 仍新鲜，不受旧 stateMtimeMs 误判',
          summaryPath: null,
          raw: '- T8-1：新启动 `started:2026-12-25 09:55`',
        },
      ],
      // Only T4-1.summary.md exists on disk, NOT T4-2.summary.md!
      summaryFiles: [{ file: 'T4-1.summary.md', mtimeMs: nowMs - 30 * 60 * 1000 }],
      knownDoneIds: ['T4-1'],
    });

    assert.equal(res.readyToCollectCount, 0);
    assert.equal(res.stalledCount, 1);
    assert.equal(res.activeCount, 1);
    assert.equal(res.orphanSummaries.length, 0);

    const t42 = res.tasks.find((t) => t.taskId === 'T4-2');
    assert.equal(t42.healthStatus, 'stalled');
    assert.equal(t42.startedSource, 'state_mtime');
    assert.equal(t42.elapsedMs, 40 * 60 * 1000);

    const t81 = res.tasks.find((t) => t.taskId === 'T8-1');
    assert.equal(t81.healthStatus, 'active');
    assert.equal(t81.startedSource, 'explicit');
    assert.equal(t81.elapsedMs, 5 * 60 * 1000);
  });

  test('tracks recent orphanSummaries without triggering needsAttention and filters old/done items', () => {
    const nowMs = new Date(2026, 11, 25, 10, 0, 0, 0).getTime();

    const res = reconcileInstanceHealth({
      leadName: 'core',
      stateMtimeMs: nowMs - 2 * 60 * 1000,
      nowMs,
      inProgress: [
        {
          taskId: 'T9-1',
          title: '正常运行',
          summaryPath: 'reports/T9-1.summary.md',
          raw: '- T9-1：正常运行 | reports/T9-1.summary.md',
        },
      ],
      summaryFiles: [
        { file: 'T1-1.summary.md', mtimeMs: nowMs - 36 * 60 * 60 * 1000 }, // > 24h old -> ignored
        { file: 'T2-1.summary.md', mtimeMs: nowMs - 2 * 60 * 60 * 1000 },  // known done -> filtered
        { file: 'T3-1.summary.md', mtimeMs: nowMs - 30 * 60 * 1000 },      // recent unlinked -> orphan
      ],
      knownDoneIds: ['T2-1'],
    });

    assert.equal(res.readyToCollectCount, 0);
    assert.equal(res.stalledCount, 0);
    assert.equal(res.activeCount, 1);
    assert.equal(res.needsAttention, false);
    assert.equal(res.orphanSummaries.length, 1);
    assert.equal(res.orphanSummaries[0].file, 'T3-1.summary.md');
    assert.equal(res.orphanSummaries[0].relPath, 'reports/T3-1.summary.md');
  });

  test('integrates with parseStateMarkdown and scans instDir/reports when summaryFiles is omitted', () => {
    const root = makeTmpDir();
    try {
      const instDir = join(root, 'demo-lead');
      const reportsDir = join(instDir, 'reports');
      mkdirSync(reportsDir, { recursive: true });

      const nowMs = new Date(2026, 11, 25, 10, 0, 0, 0).getTime();
      const stateMd = [
        '# demo-lead',
        '',
        '## 进行中',
        '- T1-1：修复超时 | `agent=conv-111` | `started:2026-12-25 09:50` | `reports/T1-1.summary.md`',
        '- T2：架构排查（执行 T2-1，`agent=conv-222`，`started:2026-12-25 09:00`）',
        '',
      ].join('\n');

      const summaryPath = join(reportsDir, 'T1-1.summary.md');
      writeFileSync(summaryPath, '结论：已完成\n', 'utf-8');
      const tsSec = (nowMs - 60_000) / 1000;
      utimesSync(summaryPath, tsSec, tsSec);

      const parsed = parseStateMarkdown(stateMd, { leadName: 'demo-lead', leadDir: instDir, nowMs });
      const res = reconcileInstanceHealth({
        leadName: 'demo-lead',
        instDir,
        stateMtimeMs: nowMs - 2 * 60 * 1000,
        inProgress: parsed.overview.inProgress,
        nowMs,
      });

      assert.equal(res.readyToCollectCount, 1);
      assert.equal(res.stalledCount, 1);
      assert.equal(res.needsAttention, true);
      assert.equal(res.tasks[0].healthStatus, 'ready_to_collect');
      assert.equal(res.tasks[0].readySummaryFile, 'reports/T1-1.summary.md');
      assert.equal(res.tasks[1].healthStatus, 'stalled');
      assert.equal(res.tasks[1].elapsedMs, 60 * 60 * 1000);
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });

  test('reconciles after:/blocked_by: dependencies across blocked -> next_ready -> active and enforces priority order', () => {
    const nowMs = new Date(2026, 11, 25, 11, 0, 0, 0).getTime();
    const staleMtimeMs = nowMs - 90 * 60 * 1000; // 90m ago (would stall non-blocked tasks without started:)

    const stateBefore = [
      '# dev-lead-core',
      '',
      '## 待拍板',
      '- **P1 · 确认发布窗口？**',
      '',
      '## 进行中',
      '- T1-1：后端核心接入 | `agent=sub-1` | `started:2026-12-25 10:50`',
      '- T2：对账模块 | `agent=sub-2` | `started:2026-12-25 10:52`',
      '- T3：UI 大改版（排期中，`after:T1,T2`）',
      '- T4：灰度验证 `BLOCKED_BY: p1 t2` | 待启动',
      '- T5：清理旧模板 `after:T0`',
      '- T6：文档同步 `after:T0` | `agent=sub-6` | `started:2026-12-25 10:55`',
      '- T7：带就绪简报但依赖未结项 `after:T1` | `reports/T7.summary.md`',
      '',
    ].join('\n');

    const parsedBefore = parseStateMarkdown(stateBefore, { leadName: 'dev-lead-core', nowMs });
    const tasksByIdBefore = Object.fromEntries(parsedBefore.overview.inProgress.map((t) => [t.taskId, t]));

    // Parser cleanly extracts dependsOn & startedAtRaw and strips meta tags from display title
    assert.deepEqual(tasksByIdBefore['T1-1'].dependsOn, []);
    assert.equal(tasksByIdBefore['T1-1'].startedAtRaw, '2026-12-25 10:50');
    assert.equal(tasksByIdBefore['T1-1'].title, '后端核心接入');
    assert.deepEqual(tasksByIdBefore['T3'].dependsOn, ['T1', 'T2']);
    assert.equal(tasksByIdBefore['T3'].title, 'UI 大改版（排期中）');
    assert.deepEqual(tasksByIdBefore['T4'].dependsOn, ['P1', 'T2']);
    assert.equal(tasksByIdBefore['T4'].title, '灰度验证 | 待启动');
    assert.deepEqual(tasksByIdBefore['T5'].dependsOn, ['T0']);
    assert.equal(tasksByIdBefore['T5'].title, '清理旧模板');

    const resBefore = reconcileInstanceHealth({
      leadName: 'dev-lead-core',
      stateMtimeMs: staleMtimeMs,
      inProgress: parsedBefore.overview.inProgress,
      pendingDecisionIds: parsedBefore.decisions.map((d) => d.decisionId),
      summaryFiles: [{ file: 'T7.summary.md', mtimeMs: nowMs - 60_000 }],
      nowMs,
      stallThresholdMs: 25 * 60 * 1000,
    });

    const hBefore = Object.fromEntries(resBefore.tasks.map((t) => [t.taskId, t]));
    assert.equal(resBefore.readyToCollectCount, 1);
    assert.equal(resBefore.blockedCount, 2);
    assert.equal(resBefore.nextReadyCount, 1);
    assert.equal(resBefore.stalledCount, 0);
    assert.equal(resBefore.activeCount, 3);
    assert.equal(resBefore.needsAttention, true);

    // T1-1 counts as both T1-1 and parent T1, blocking T3 along with T2
    assert.equal(hBefore['T3'].healthStatus, 'blocked');
    assert.deepEqual(hBefore['T3'].blockingDeps, ['T1', 'T2']);
    // T4 is blocked by pendingDecision P1 and inProgress T2
    assert.equal(hBefore['T4'].healthStatus, 'blocked');
    assert.deepEqual(hBefore['T4'].blockingDeps, ['P1', 'T2']);
    // T5 has no active deps, no agentId, and stale stateMtimeMs -> next_ready wins over stalled
    assert.equal(hBefore['T5'].healthStatus, 'next_ready');
    assert.deepEqual(hBefore['T5'].blockingDeps, []);
    // T6 has finished dep + active agent + no queued marker -> active
    assert.equal(hBefore['T6'].healthStatus, 'active');
    assert.deepEqual(hBefore['T6'].blockingDeps, []);
    // T7 has unfinished dep T1 BUT ready summary on disk -> ready_to_collect wins over blocked
    assert.equal(hBefore['T7'].healthStatus, 'ready_to_collect');
    assert.equal(hBefore['T7'].readySummaryFile, 'reports/T7.summary.md');

    // Now T1-1, T2 finish and P1 is resolved: T3 & T4 unlock into next_ready (needsAttention = false)
    const stateAfter = [
      '# dev-lead-core',
      '',
      '## 待拍板',
      '- （无）',
      '',
      '## 进行中',
      '- T3：UI 大改版（排期中，`after:T1,T2`）',
      '- T4：灰度验证 `blocked_by:P1,T2` | queued',
      '',
    ].join('\n');

    const parsedAfter = parseStateMarkdown(stateAfter, { leadName: 'dev-lead-core', nowMs });
    const resAfter = reconcileInstanceHealth({
      leadName: 'dev-lead-core',
      stateMtimeMs: staleMtimeMs,
      inProgress: parsedAfter.overview.inProgress,
      pendingDecisionIds: parsedAfter.decisions.map((d) => d.decisionId),
      summaryFiles: [],
      nowMs,
      stallThresholdMs: 25 * 60 * 1000,
    });

    assert.equal(resAfter.blockedCount, 0);
    assert.equal(resAfter.nextReadyCount, 2);
    assert.equal(resAfter.stalledCount, 0);
    assert.equal(resAfter.readyToCollectCount, 0);
    assert.equal(resAfter.needsAttention, false);
    assert.equal(resAfter.tasks[0].healthStatus, 'next_ready');
    assert.deepEqual(resAfter.tasks[0].blockingDeps, []);
    assert.equal(resAfter.tasks[1].healthStatus, 'next_ready');
    assert.deepEqual(resAfter.tasks[1].blockingDeps, []);
  });
});

describe('audit-log.mjs — append-only immutable events.jsonl', () => {
  test('appends single-line JSON with 0600 mode, auto ts/iso, and reads reverse chronological order', () => {
    const home = makeTmpDir();
    try {
      const ok1 = appendAuditEvent(home, 'dev-lead-core', {
        type: 'task_dispatched',
        taskId: 'T6-1',
        ts: 1_766_630_000_000,
      });
      const ok2 = appendAuditEvent(home, 'dev-lead-core', {
        type: 'summary_ready',
        taskId: 'T6-1',
        note: 'line1\nline2',
        ts: 1_766_630_060_000,
      });
      const ok3 = appendAuditEvent(home, 'dev-lead-core', {
        type: 'decision_resolved',
        decisionId: 'P1',
      });

      assert.equal(ok1, true);
      assert.equal(ok2, true);
      assert.equal(ok3, true);

      const logPath = resolveAuditLogPath(home, 'dev-lead-core');
      assert.ok(logPath);
      const mode = statSync(logPath).mode & 0o777;
      assert.equal(mode, 0o600);

      // Verify strictly one JSON object per line even when string fields contain newlines
      const rawLines = readFileSync(logPath, 'utf-8').trim().split('\n');
      assert.equal(rawLines.length, 3);

      const recent2 = readRecentAuditEvents(home, 'dev-lead-core', { limit: 2 });
      assert.equal(recent2.length, 2);
      assert.equal(recent2[0].type, 'decision_resolved');
      assert.equal(typeof recent2[0].ts, 'number');
      assert.equal(typeof recent2[0].iso, 'string');
      assert.equal(recent2[1].type, 'summary_ready');
      assert.equal(recent2[1].note, 'line1\nline2');
      assert.equal(recent2[1].iso, new Date(1_766_630_060_000).toISOString());

      const all = readRecentAuditEvents(home, 'dev-lead-core', { limit: 10 });
      assert.equal(all.length, 3);
      assert.equal(all[2].type, 'task_dispatched');
    } finally {
      rmSync(home, { recursive: true, force: true });
    }
  });

  test('tolerates corrupt JSONL lines, blank lines, and non-object JSON entries', () => {
    const home = makeTmpDir();
    try {
      const instDir = join(home, 'daily-bugs');
      mkdirSync(instDir, { recursive: true });
      const logPath = join(instDir, 'events.jsonl');
      writeFileSync(
        logPath,
        [
          JSON.stringify({ ts: 1000, iso: new Date(1000).toISOString(), type: 'first' }),
          '{corrupt-json-line',
          '',
          '"plain-string"',
          '[1, 2, 3]',
          'null',
          JSON.stringify({ ts: 3000, iso: new Date(3000).toISOString(), type: 'third' }),
          '   {truncated',
          JSON.stringify({ ts: 2000, iso: new Date(2000).toISOString(), type: 'second' }),
        ].join('\n') + '\n',
        'utf-8',
      );

      const events = readRecentAuditEvents(home, 'daily-bugs', { limit: 10 });
      assert.deepEqual(
        events.map((e) => e.type),
        ['third', 'second', 'first'],
      );
    } finally {
      rmSync(home, { recursive: true, force: true });
    }
  });

  test('rejects invalid instance names and fails open silently on unwritable paths', () => {
    const home = makeTmpDir();
    try {
      for (const badName of ['../escape', '.hidden', 'a/b', 'a\\b', '', '   ']) {
        assert.equal(resolveAuditLogPath(home, badName), null);
        assert.equal(appendAuditEvent(home, badName, { type: 'bad' }), false);
        assert.deepEqual(readRecentAuditEvents(home, badName), []);
      }

      // Reject non-object events without throwing
      assert.equal(appendAuditEvent(home, 'safe-lead', null), false);
      assert.equal(appendAuditEvent(home, 'safe-lead', ['not-object']), false);

      // Missing file returns empty list
      assert.deepEqual(readRecentAuditEvents(home, 'nonexistent-lead'), []);

      // Unwritable target (regular file blocking instance directory) fails silently
      const blocker = join(home, 'blocked-lead');
      writeFileSync(blocker, 'not-a-directory', 'utf-8');
      assert.equal(appendAuditEvent(home, 'blocked-lead', { type: 'should_fail_silently' }), false);
      assert.deepEqual(readRecentAuditEvents(home, 'blocked-lead'), []);
    } finally {
      rmSync(home, { recursive: true, force: true });
    }
  });
});
