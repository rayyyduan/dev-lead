/**
 * Comprehensive zero-dependency Node test suite for dev-lead-panel
 * (parser.mjs + server.mjs: decisions, snooze, SSE, decide dedup & projectId, file whitelist & Range 206).
 */

import assert from 'node:assert/strict';
import { execFileSync, spawn } from 'node:child_process';
import {
  chmodSync,
  copyFileSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  statSync,
  symlinkSync,
  utimesSync,
  writeFileSync,
} from 'node:fs';
import { request as httpRequest } from 'node:http';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { after, before, describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

import { parseSinceTimestamp, parseStateMarkdown, scanDevLeadHome } from '../plugins/dev-lead-panel/sidecars/panel/parser.mjs';
import { computeSnoozeUntilMs, formatDecisionMessage, startServer } from '../plugins/dev-lead-panel/sidecars/panel/server.mjs';
import { readRecentAuditEvents } from '../plugins/dev-lead-panel/sidecars/panel/lib/infra/audit-log.mjs';
import { createDirectoryWatcher } from '../plugins/dev-lead-panel/sidecars/panel/lib/infra/watcher.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = resolve(__dirname, '..');
const SERVER_PATH = join(REPO_ROOT, 'plugins', 'dev-lead-panel', 'sidecars', 'panel', 'server.mjs');

function reqJson(baseUrl, path, { method = 'GET', headers = {}, body = null } = {}) {
  return new Promise((resolvePromise, reject) => {
    const url = new URL(path, baseUrl);
    const reqHeaders = { ...headers };
    let payload = null;
    if (body !== null) {
      payload = typeof body === 'string' ? body : JSON.stringify(body);
      if (!reqHeaders['Content-Type']) reqHeaders['Content-Type'] = 'application/json';
      reqHeaders['Content-Length'] = Buffer.byteLength(payload);
    }

    const req = httpRequest(
      {
        hostname: url.hostname,
        port: url.port,
        path: `${url.pathname}${url.search}`,
        method,
        headers: reqHeaders,
      },
      (res) => {
        const chunks = [];
        res.on('data', (c) => chunks.push(c));
        res.on('end', () => {
          const buf = Buffer.concat(chunks);
          let json = null;
          try {
            json = JSON.parse(buf.toString('utf-8'));
          } catch {
            json = null;
          }
          resolvePromise({
            status: res.statusCode,
            headers: res.headers,
            buffer: buf,
            text: buf.toString('utf-8'),
            json,
          });
        });
      },
    );
    req.on('error', reject);
    if (payload !== null) req.write(payload);
    req.end();
  });
}

describe('parser.mjs — lenient markdown decision parser', () => {
  test('parses recommended per-item format, strips noise, merges issue URL, classifies evidences', () => {
    const tmp = mkdtempSync(join(tmpdir(), 'dev-lead-parser-'));
    try {
      const leadDir = join(tmp, 'frontend');
      mkdirSync(join(leadDir, 'reports'), { recursive: true });
      const reportFile = join(leadDir, 'reports', 'T3-1.md');
      const videoFile = join(tmp, 'demo-flow.mp4');
      const imageFile = join(tmp, 'preview.png');
      writeFileSync(reportFile, '# Report\nDetails here.\n', 'utf-8');
      writeFileSync(videoFile, 'mp4-bytes');
      writeFileSync(imageFile, 'png-bytes');

      const md = [
        '# frontend',
        '',
        '专属前缀：> 🐱：测试猫语',
        '',
        '## 待拍板',
        `- **P1 · 修复大文件转存的超限提示，并重发 PR？** \`since:2026-12-24 19:15\` \`#1042\``,
        '  - 背景：直传入口已有校验，转存入口漏校验会报错。',
        '  - 影响：仅改前端校验和提示，协议不变。',
        `  - 证据：[🎬 录屏 0:18](${videoFile}) | [📄 详报](reports/T3-1.md) | [截图](${imageFile}) | [#1042](https://example.com/issues/1042) | [设计文档](https://docs.example.com/spec)`,
        '  - 选项：★ 修复并重发 PR | 暂不修改',
        '',
        '## 进行中',
        '- T1：普通任务',
      ].join('\n');

      const parsed = parseStateMarkdown(md, {
        leadName: 'frontend',
        owner: 'conv-front-01',
        leadDir,
        fallbackSinceMs: 1_700_000_000_000,
      });

      assert.equal(parsed.decisions.length, 1);
      const d = parsed.decisions[0];
      assert.equal(d.key, 'frontend::P1');
      assert.equal(d.decisionId, 'P1');
      assert.equal(d.title, '修复大文件转存的超限提示，并重发 PR？');
      assert.equal(d.sinceSource, 'explicit');
      assert.equal(d.sinceMs, parseSinceTimestamp('2026-12-24 19:15'));

      // Background/impact label prefixes are stripped cleanly
      assert.equal(d.bodyLines.length, 2);
      assert.equal(d.bodyLines[0], '直传入口已有校验，转存入口漏校验会报错。');
      assert.equal(d.bodyLines[1], '仅改前端校验和提示，协议不变。');
      assert.ok(!d.body.includes('背景：'));
      assert.ok(!d.body.includes('影响：'));

      // Issue #1042 merged with URL and NOT duplicated into evidences
      assert.deepEqual(d.issue, { id: '#1042', url: 'https://example.com/issues/1042' });
      assert.equal(d.evidences.length, 4);
      assert.equal(d.evidences[0].kind, 'video');
      assert.equal(d.evidences[0].label, '录屏 0:18');
      assert.equal(d.evidences[0].path, videoFile);

      assert.equal(d.evidences[1].kind, 'report');
      assert.equal(d.evidences[1].label, '详报');
      assert.equal(d.evidences[1].path, reportFile);

      assert.equal(d.evidences[2].kind, 'image');
      assert.equal(d.evidences[2].label, '截图');

      assert.equal(d.evidences[3].kind, 'link');
      assert.equal(d.evidences[3].label, '设计文档');
      assert.equal(d.evidences[3].url, 'https://docs.example.com/spec');

      // Options parsed cleanly with recommended flag and NO star in label
      assert.deepEqual(d.options, [
        { label: '修复并重发 PR', recommended: true },
        { label: '暂不修改', recommended: false },
      ]);
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }
  });

  test('remains 100% compatible with legacy, handwritten, and minimal single-line bullets', () => {
    const tmp = mkdtempSync(join(tmpdir(), 'dev-lead-legacy-'));
    try {
      const leadDir = join(tmp, 'ops');
      mkdirSync(join(leadDir, 'reports'), { recursive: true });
      const reportFile = join(leadDir, 'reports', 'T2-1.md');
      writeFileSync(reportFile, '# Rollback Report\n', 'utf-8');

      const fallbackMs = 1_766_500_000_000;
      const md = [
        '# ops',
        '',
        '## 待拍板',
        '- **P1（回滚策略）**：原因：上线后偶发超时，看 [详报](reports/T2-1.md) 和 [工单](https://example.com/issues/88) `#88`',
        '- 是否开启新缓存开关？',
        '- **P3 · 嵌套选项测试**',
        '  - 风险：可能增加冷启动耗时',
        '  - 选项：',
        '    - 启用（推荐）',
        '    - 保持关闭',
        '- **T4-1（子项标签选项测试）**：',
        '  - **推荐 选项 A**：直接合并发布',
        '  - **选项 B**：暂留本地分支',
        '- （无）',
      ].join('\n');

      const parsed = parseStateMarkdown(md, {
        leadName: 'ops',
        owner: 'conv-ops-01',
        leadDir,
        fallbackSinceMs: fallbackMs,
      });

      assert.equal(parsed.decisions.length, 4);

      const d1 = parsed.decisions[0];
      assert.equal(d1.decisionId, 'P1');
      assert.equal(d1.title, '回滚策略');
      assert.ok(!d1.body.includes('原因：'));
      assert.equal(d1.sinceSource, 'mtime');
      assert.equal(d1.sinceMs, fallbackMs);
      assert.deepEqual(d1.issue, { id: '#88', url: 'https://example.com/issues/88' });
      assert.equal(d1.evidences.length, 1);
      assert.equal(d1.evidences[0].kind, 'report');
      assert.equal(d1.evidences[0].path, reportFile);

      const d2 = parsed.decisions[1];
      assert.match(d2.decisionId, /^D-[0-9a-f]{6}$/);
      assert.equal(d2.title, '是否开启新缓存开关？');
      assert.deepEqual(d2.options, []);
      assert.equal(d2.sinceSource, 'mtime');
      assert.equal(d2.sinceMs, fallbackMs);

      const d3 = parsed.decisions[2];
      assert.equal(d3.decisionId, 'P3');
      assert.equal(d3.title, '嵌套选项测试');
      assert.equal(d3.body, '可能增加冷启动耗时');
      assert.deepEqual(d3.options, [
        { label: '启用', recommended: true },
        { label: '保持关闭', recommended: false },
      ]);

      const d4 = parsed.decisions[3];
      assert.equal(d4.decisionId, 'T4-1');
      assert.equal(d4.title, '子项标签选项测试');
      assert.deepEqual(d4.options, [
        { label: '选项 A', recommended: true },
        { label: '选项 B', recommended: false },
      ]);
      assert.ok(d4.body.includes('直接合并发布'));
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }
  });

  test('scanDevLeadHome reads state.md mtime fallback and .owner across instances', () => {
    const tmp = mkdtempSync(join(tmpdir(), 'dev-lead-scan-'));
    try {
      const inst = join(tmp, 'alpha');
      mkdirSync(inst, { recursive: true });
      writeFileSync(join(inst, '.owner'), 'conv-alpha-1234\n', 'utf-8');
      const stateFile = join(inst, 'state.md');
      writeFileSync(stateFile, '# alpha\n\n## 待拍板\n- 检查依赖版本是否升级\n', 'utf-8');
      const targetTime = new Date('2026-12-20T10:00:00Z');
      utimesSync(stateFile, targetTime, targetTime);

      const instances = scanDevLeadHome(tmp);
      assert.equal(instances.length, 1);
      assert.equal(instances[0].name, 'alpha');
      assert.equal(instances[0].owner, 'conv-alpha-1234');
      assert.equal(instances[0].parsed.decisions.length, 1);
      assert.equal(Math.floor(instances[0].parsed.decisions[0].sinceMs / 1000), Math.floor(targetTime.getTime() / 1000));
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }
  });

  test('formatDecisionMessage and computeSnoozeUntilMs produce expected outputs', () => {
    assert.equal(
      formatDecisionMessage({
        decisionId: 'P1',
        title: '修复超限提示？',
        selectedOption: '修复并重发 PR',
        note: '先补单测再提',
      }),
      '[拍板 P1 · 修复超限提示？] 修复并重发 PR；补充：先补单测再提',
    );
    assert.equal(
      formatDecisionMessage({
        decisionId: 'P2',
        title: '安装目标',
        selectedOption: '',
        note: '先发测试环境',
      }),
      '[拍板 P2 · 安装目标] 先发测试环境',
    );

    const base = new Date(2026, 11, 24, 14, 30, 0, 0).getTime();
    assert.equal(computeSnoozeUntilMs('15m', null, base), base + 15 * 60_000);
    assert.equal(computeSnoozeUntilMs('1h', null, base), base + 60 * 60_000);
    const tomorrow = new Date(computeSnoozeUntilMs('tomorrow', null, base));
    assert.equal(tomorrow.getDate(), 25);
    assert.equal(tomorrow.getHours(), 9);
    assert.equal(tomorrow.getMinutes(), 0);
  });

  test('deduplicates decisionId cleanly, supports ordered lists & heading suffixes, and avoids swallowing unrelated numeric URLs', () => {
    const md = [
      '# api',
      '',
      '## 待拍板（3）',
      '1. **P1 · 第一条同名提案** `#1042`',
      '   - 证据：[设计规范](https://docs.example.com/v2/1042) | [#1042](https://github.com/org/repo/issues/1042)',
      '2. **P1 · 第二条同名提案**',
      '   - 选项：★ 推进 | 搁置',
    ].join('\n');

    const parsed = parseStateMarkdown(md, { leadName: 'api', owner: 'conv-api-1' });
    assert.equal(parsed.decisions.length, 2);
    assert.equal(parsed.decisions[0].key, 'api::P1');
    assert.equal(parsed.decisions[0].decisionId, 'P1');
    assert.equal(parsed.decisions[1].key, 'api::P1-2');
    assert.equal(parsed.decisions[1].decisionId, 'P1-2');

    // Legacy pendingDecisions also picks up heading with count suffix and ordered bullets
    assert.equal(parsed.pendingDecisions.length, 2);

    // Unrelated docs URL ending with /1042 must NOT be swallowed into issue #1042
    assert.deepEqual(parsed.decisions[0].issue, {
      id: '#1042',
      url: 'https://github.com/org/repo/issues/1042',
    });
    assert.equal(parsed.decisions[0].evidences.length, 1);
    assert.equal(parsed.decisions[0].evidences[0].url, 'https://docs.example.com/v2/1042');
  });

  test('leniently parses overview workspace, non-placeholder monitors, and inProgress tasks across bullet styles', () => {
    const md = [
      '# dev-lead-core',
      '',
      '专属前缀：> 🐱：猫语测试',
      '更新时间：2026-12-24 18:30',
      '',
      '## 环境与监听',
      '- 工作目录：/workspace/app（分支 `main`）',
      '- 当前监听：PR #42 CI 流水线',
      '- 定时观察错误率面板',
      '- 暂无',
      '',
      '## 待拍板',
      '- （无）',
      '',
      '## 进行中',
      '- **T17 · 实现在途总览**：`T17-1` `agent=sub-alpha-01` | 简报 `reports/T17-1.summary.md`',
      '  - 子备注：后端 + 前端分层实现',
      '* T17-2 验证窄屏布局 agent=sub-flash-02 [flash] | 简报 reports/T17-2.summary.md',
      '1. **P1 · 排查并发锁**',
      '   - 执行者：`agent=sub-lock-03` [flash]',
      '   - 产物：[简报](reports/P1-1.summary.md)',
      '- 整理发布脚本（无编号任务）',
      '- （无）',
      '- none',
    ].join('\n');

    const parsed = parseStateMarkdown(md, { leadName: 'dev-lead-core', owner: 'conv-core-1' });
    assert.equal(parsed.overview.workspace, '/workspace/app（分支 main）');
    assert.deepEqual(parsed.overview.monitors, ['PR #42 CI 流水线', '定时观察错误率面板']);
    assert.equal(parsed.overview.inProgress.length, 4);

    const [t1, t2, t3, t4] = parsed.overview.inProgress;
    assert.equal(t1.taskId, 'T17');
    assert.equal(t1.title, '实现在途总览');
    assert.equal(t1.agentId, 'sub-alpha-01');
    assert.equal(t1.modelTier, null);
    assert.equal(t1.summaryPath, 'reports/T17-1.summary.md');
    assert.deepEqual(t1.sublines, ['子备注：后端 + 前端分层实现']);
    assert.ok(t1.raw.includes('agent=sub-alpha-01'));

    assert.equal(t2.taskId, 'T17-2');
    assert.equal(t2.title, '验证窄屏布局');
    assert.equal(t2.agentId, 'sub-flash-02');
    assert.equal(t2.modelTier, 'flash');
    assert.equal(t2.summaryPath, 'reports/T17-2.summary.md');

    assert.equal(t3.taskId, 'P1');
    assert.equal(t3.title, '排查并发锁');
    assert.equal(t3.agentId, 'sub-lock-03');
    assert.equal(t3.modelTier, 'flash');
    assert.equal(t3.summaryPath, 'reports/P1-1.summary.md');
    assert.equal(t3.sublines.length, 2);

    assert.equal(t4.taskId, null);
    assert.equal(t4.title, '整理发布脚本（无编号任务）');
    assert.equal(t4.agentId, null);
    assert.equal(t4.modelTier, null);
    assert.equal(t4.summaryPath, null);

    // Placeholder-only environment & inProgress sections yield empty overview arrays
    const emptyMd = [
      '# quiet',
      '## 环境与监听',
      '- 工作目录：/tmp/quiet',
      '- 当前监听：（无）',
      '## 进行中',
      '- 暂无',
    ].join('\n');
    const quiet = parseStateMarkdown(emptyMd, { leadName: 'quiet' });
    assert.equal(quiet.overview.workspace, '/tmp/quiet');
    assert.deepEqual(quiet.overview.monitors, []);
    assert.deepEqual(quiet.overview.inProgress, []);
  });
});

describe('watcher.mjs — non-recursive fallback watches subdirs, reports/, ignores internal files, and prunes deleted dirs', () => {
  test('detects changes in newly added instance & reports/ and prunes deleted dirs', async () => {
    const tmp = mkdtempSync(join(tmpdir(), 'dev-lead-watch-'));
    let events = 0;
    const watcher = createDirectoryWatcher(tmp, () => { events += 1; }, {
      debounceMs: 40,
      forceNonRecursive: true,
    });
    try {
      assert.equal(watcher.isRecursive, false);
      // Internal files must NOT trigger SSE
      writeFileSync(join(tmp, '.pending-ack.json'), '{}\n', 'utf-8');
      writeFileSync(join(tmp, '.install-meta.json'), '{}\n', 'utf-8');
      writeFileSync(join(tmp, '.update-check.json'), '{}\n', 'utf-8');
      writeFileSync(join(tmp, '.lock'), '', 'utf-8');
      await new Promise((r) => setTimeout(r, 100));
      assert.equal(events, 0);

      // Create new instance + reports/ dynamically and refresh
      const instDir = join(tmp, 'gamma');
      const reportsDir = join(instDir, 'reports');
      mkdirSync(reportsDir, { recursive: true });
      watcher.refresh();
      assert.ok(watcher.watchedCount >= 3, 'should watch root, instance dir, and reports dir');

      // Let the mkdirSync debounce settle before testing events.jsonl suppression
      await new Promise((r) => setTimeout(r, 100));

      // Audit log appends inside an instance dir must NOT trigger SSE echo
      events = 0;
      writeFileSync(join(instDir, 'events.jsonl'), '{"type":"decision_sent"}\n', 'utf-8');
      await new Promise((r) => setTimeout(r, 100));
      assert.equal(events, 0);

      events = 0;
      writeFileSync(join(reportsDir, 'T1.md'), '# Updated report\n', 'utf-8');
      await new Promise((r) => setTimeout(r, 120));
      assert.ok(events >= 1, 'should emit event on reports/ file change');

      // Delete instance dir and verify stale watchers are pruned on refresh
      rmSync(instDir, { recursive: true, force: true });
      watcher.refresh();
      assert.equal(watcher.watchedCount, 1);
    } finally {
      watcher.close();
      rmSync(tmp, { recursive: true, force: true });
    }
  });
});

describe('server.mjs — full HTTP, SSE, Snooze, Decide Dedup, and File Whitelist integration', () => {
  let tmpDir;
  let devLeadHome;
  let outsideDir;
  let linkedVideoFile;
  let unlinkedSecretFile;
  let mockLogFile;
  let mockFailFlagFile;
  let proc;
  let baseUrl;
  let panelUrl;
  const token = 'panel-unit-test-token-987654';
  const videoBytes = Buffer.from(Array.from({ length: 2048 }, (_, i) => i % 256));

  before(async () => {
    tmpDir = mkdtempSync(join(tmpdir(), 'dev-lead-server-test-'));
    devLeadHome = join(tmpDir, 'dev-lead');
    outsideDir = join(tmpDir, 'outside');
    mkdirSync(outsideDir, { recursive: true });

    linkedVideoFile = join(outsideDir, 'recording.mp4');
    unlinkedSecretFile = join(outsideDir, 'secret.txt');
    writeFileSync(linkedVideoFile, videoBytes);
    writeFileSync(unlinkedSecretFile, 'TOP SECRET SHOULD NOT BE READ');

    // Instance 1: frontend (older item P1 + newer item P2 + 2 inProgress + 1 monitor + 5 summaries)
    const instA = join(devLeadHome, 'frontend');
    mkdirSync(join(instA, 'reports'), { recursive: true });
    writeFileSync(join(instA, '.owner'), 'conv-frontend-001\n', 'utf-8');
    writeFileSync(join(instA, 'reports', 'T3-1.md'), '# 详细报告\n\n- 根因已定位\n', 'utf-8');
    const summarySpecs = [
      ['T1-1.summary.md', '结论：早期简报 1\n', new Date('2026-12-24T08:00:00Z')],
      ['T1-2.summary.md', '结论：早期简报 2\n', new Date('2026-12-24T09:00:00Z')],
      ['T2-1.summary.md', '结论：中期简报 3\n', new Date('2026-12-24T10:00:00Z')],
      ['T3-2.summary.md', '结论：无详报简报 4\n', new Date('2026-12-24T11:00:00Z')],
      ['T3-1.summary.md', '结论：最新简报 5（带完整报告）\n验证：TEST_VERIFIED\n', new Date('2026-12-24T12:00:00Z')],
    ];
    for (const [name, content, ts] of summarySpecs) {
      const p = join(instA, 'reports', name);
      writeFileSync(p, content, 'utf-8');
      utimesSync(p, ts, ts);
    }
    symlinkSync(unlinkedSecretFile, join(instA, 'reports', 'evil-link.txt'));
    writeFileSync(
      join(instA, 'state.md'),
      [
        '# frontend',
        '',
        '专属前缀：> 🐱：前端测试猫语',
        '更新时间：2026-12-24 12:05',
        '',
        '## 环境与监听',
        '- 工作目录：/workspace/frontend（分支 `feat/panel`）',
        '- 当前监听：PR #1042 CI 构建状态',
        '',
        '## 待拍板',
        `- **P1 · 修复大文件转存超限提示？** \`since:2026-12-24 10:00\` \`#1042\``,
        '  - 背景：转存入口漏校验会报错。',
        `  - 证据：[录屏 0:18](${linkedVideoFile}) | [详报](reports/T3-1.md) | [#1042](https://example.com/issues/1042)`,
        '  - 选项：★ 修复并重发 PR | 暂不修改',
        '- **P2 · 是否升级图标库版本？** `since:2026-12-24 12:00`',
        '  - 选项：升级 | 暂缓',
        '',
        '## 进行中',
        '- **T3-1 · 修复大文件校验提示**：`agent=fe-agent-1` | 简报 `reports/T3-1.summary.md`',
        '- T3-2 补充图标回归单测 `agent=fe-agent-2` [flash]',
      ].join('\n'),
      'utf-8',
    );

    // Instance 2: backend (middle timestamp + 1 inProgress + 0 monitors)
    const instB = join(devLeadHome, 'backend');
    mkdirSync(join(instB, 'reports'), { recursive: true });
    writeFileSync(join(instB, '.owner'), 'conv-backend-002\n', 'utf-8');
    writeFileSync(
      join(instB, 'state.md'),
      [
        '# backend',
        '',
        '## 环境与监听',
        '- 工作目录：/workspace/backend',
        '- 当前监听：（无）',
        '',
        '## 待拍板',
        '- **P1 · 数据库连接池上限调整？** `since:2026-12-24 11:00`',
        '  - 背景：高峰期偶发排队。',
        '  - 选项：★ 调大到 50 | 维持现状',
        '',
        '## 进行中',
        '- T9 · 连接池压测评估 `agent=be-agent-1` [flash]',
      ].join('\n'),
      'utf-8',
    );

    // Mock ANTIGRAVITY_AGENTAPI_EXE
    mockLogFile = join(tmpDir, 'mock-agentapi.jsonl');
    mockFailFlagFile = join(tmpDir, 'mock-should-fail');
    const mockExe = join(tmpDir, 'mock-ls.mjs');
    writeFileSync(
      mockExe,
      `#!/usr/bin/env node
import { appendFileSync, existsSync } from 'node:fs';
const args = process.argv.slice(2);
appendFileSync(${JSON.stringify(mockLogFile)}, JSON.stringify({
  args,
  projectId: process.env.ANTIGRAVITY_PROJECT_ID || '',
}) + '\\n');
if (args[0] === 'agentapi' && args[1] === 'get-conversation-metadata') {
  const convId = args[2];
  const pid = convId === 'conv-backend-002' ? 'proj-backend-222' : 'proj-frontend-111';
  console.log(JSON.stringify({ response: { conversationMetadata: { metadata: { projectId: pid } } } }));
  process.exit(0);
}
if (args[0] === 'agentapi' && args[1] === 'send-message') {
  if (existsSync(${JSON.stringify(mockFailFlagFile)})) {
    console.log(JSON.stringify({ error: 'simulated transport error' }));
    process.exit(1);
  }
  console.log(JSON.stringify({ response: { delivered: true } }));
  process.exit(0);
}
console.log(JSON.stringify({ error: 'unexpected command' }));
process.exit(1);
`,
      'utf-8',
    );
    chmodSync(mockExe, 0o755);

    proc = spawn('node', [SERVER_PATH], {
      env: {
        ...process.env,
        DEV_LEAD_HOME: devLeadHome,
        ANTIGRAVITY_SIDECAR_WEB_PORT: '0',
        ANTIGRAVITY_SIDECAR_UI_TOKEN: token,
        ANTIGRAVITY_AGENTAPI_EXE: mockExe,
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    });

    // Wait for .panel-url to appear
    const panelUrlPath = join(devLeadHome, '.panel-url');
    const deadline = Date.now() + 5000;
    while (Date.now() < deadline) {
      if (existsSync(panelUrlPath)) {
        const content = readFileSync(panelUrlPath, 'utf-8').trim();
        if (content.startsWith('http://127.0.0.1:')) {
          panelUrl = content;
          const u = new URL(content);
          baseUrl = `${u.protocol}//${u.host}`;
          break;
        }
      }
      await new Promise((r) => setTimeout(r, 40));
    }
    assert.ok(baseUrl, 'Server did not write .panel-url in time');
  });

  after(async () => {
    if (proc && proc.exitCode === null) {
      proc.kill('SIGTERM');
      await new Promise((resolveExit) => {
        proc.once('exit', resolveExit);
        setTimeout(() => {
          if (proc.exitCode === null) proc.kill('SIGKILL');
          resolveExit();
        }, 3000);
      });
    }
    assert.equal(existsSync(join(devLeadHome, '.panel-url')), false, '.panel-url should be cleaned up on shutdown');
    rmSync(tmpDir, { recursive: true, force: true });
  });

  test('writes tokenized .panel-url with 0600 permissions and serves static assets', async () => {
    const u = new URL(panelUrl);
    assert.equal(u.searchParams.get('token'), token);
    const mode = statSync(join(devLeadHome, '.panel-url')).mode & 0o777;
    assert.equal(mode, 0o600);

    const health = await reqJson(baseUrl, '/health');
    assert.equal(health.status, 200);
    assert.equal(health.json.ok, true);
    assert.equal(health.json.tokenRequired, true);
    assert.ok(['notify', 'auto', 'off'].includes(health.json.updateMode));

    for (const [assetPath, expectedMime] of [
      ['/', 'text/html'],
      ['/styles.css', 'text/css'],
      ['/app.js', 'application/javascript'],
      ['/preload.js', 'application/javascript'],
      ['/favicon.svg', 'image/svg+xml'],
    ]) {
      const res = await reqJson(baseUrl, assetPath);
      assert.equal(res.status, 200, `${assetPath} should return 200`);
      assert.ok(String(res.headers['content-type']).includes(expectedMime));
    }
    const ico = await reqJson(baseUrl, '/favicon.ico');
    assert.equal(ico.status, 204);
  });

  test('enforces token authentication on all /api/* endpoints', async () => {
    for (const [method, path, body] of [
      ['GET', '/api/decisions', null],
      ['GET', '/api/overview', null],
      ['GET', '/api/events', null],
      ['GET', '/api/update/status', null],
      ['POST', '/api/update/apply', {}],
      ['GET', '/api/file?lead=frontend&path=reports/T3-1.md', null],
      ['POST', '/api/snooze', { leadName: 'frontend', decisionId: 'P1', duration: '15m' }],
      ['POST', '/api/unsnooze', { all: true }],
      ['POST', '/api/decide', { leadName: 'frontend', decisionId: 'P1', selectedOption: '暂不修改' }],
    ]) {
      const noTok = await reqJson(baseUrl, path, { method, body });
      assert.equal(noTok.status, 401, `${method} ${path} must reject missing token`);

      const badTok = await reqJson(baseUrl, path, {
        method,
        headers: { 'X-Sidecar-Token': 'wrong-secret' },
        body,
      });
      assert.equal(badTok.status, 401, `${method} ${path} must reject invalid token`);
    }
  });

  test('GET /api/decisions sorts oldest-first and filters by scope=current vs scope=all', async () => {
    const allRes = await reqJson(baseUrl, '/api/decisions?conversationId=conv-frontend-001&scope=all', {
      headers: { 'X-Sidecar-Token': token },
    });
    assert.equal(allRes.status, 200);
    assert.equal(allRes.json.currentLead, 'frontend');
    assert.equal(allRes.json.scope, 'all');
    assert.equal(allRes.json.decisions.length, 3);
    assert.deepEqual(
      allRes.json.decisions.map((d) => d.key),
      ['frontend::P1', 'backend::P1', 'frontend::P2'],
    );
    assert.equal(allRes.json.totalInProgress, 3);
    assert.equal(allRes.json.totalInProgressAll, 3);
    assert.equal(allRes.json.totalAlerts, 2);
    assert.equal(allRes.json.totalAlertsAll, 2);
    const feMeta = allRes.json.instances.find((i) => i.name === 'frontend');
    const beMeta = allRes.json.instances.find((i) => i.name === 'backend');
    assert.equal(feMeta.inProgressCount, 2);
    assert.equal(feMeta.monitorCount, 1);
    assert.equal(feMeta.alertCount, 2);
    assert.equal(beMeta.inProgressCount, 1);
    assert.equal(beMeta.monitorCount, 0);
    assert.equal(beMeta.alertCount, 0);

    const curRes = await reqJson(baseUrl, '/api/decisions?conversationId=conv-frontend-001&scope=current', {
      headers: { 'X-Sidecar-Token': token },
    });
    assert.equal(curRes.status, 200);
    assert.equal(curRes.json.decisions.length, 2);
    assert.deepEqual(
      curRes.json.decisions.map((d) => d.key),
      ['frontend::P1', 'frontend::P2'],
    );
    assert.equal(curRes.json.otherInstancesPendingCount, 1);
    assert.equal(curRes.json.totalPendingAll, 3);
    assert.equal(curRes.json.totalInProgress, 2);
    assert.equal(curRes.json.totalInProgressAll, 3);
    assert.equal(curRes.json.totalAlerts, 2);
    assert.equal(curRes.json.totalAlertsAll, 2);

    const leadBeRes = await reqJson(baseUrl, '/api/decisions?lead=backend', {
      headers: { 'X-Sidecar-Token': token },
    });
    assert.equal(leadBeRes.status, 200);
    assert.equal(leadBeRes.json.scope, 'lead');
    assert.equal(leadBeRes.json.activeLeadFilter, 'backend');
    assert.deepEqual(
      leadBeRes.json.decisions.map((d) => d.key),
      ['backend::P1'],
    );
    assert.equal(leadBeRes.json.otherInstancesPendingCount, 2);
    assert.equal(leadBeRes.json.totalPendingAll, 3);
    assert.equal(leadBeRes.json.totalAlerts, 0);
    assert.equal(leadBeRes.json.totalAlertsAll, 2);

    const leadFeRes = await reqJson(baseUrl, '/api/decisions?lead=frontend', {
      headers: { 'X-Sidecar-Token': token },
    });
    assert.equal(leadFeRes.status, 200);
    assert.equal(leadFeRes.json.scope, 'lead');
    assert.equal(leadFeRes.json.activeLeadFilter, 'frontend');
    assert.equal(leadFeRes.json.otherInstancesPendingCount, 1);
    assert.equal(leadFeRes.json.totalPendingAll, 3);
    assert.equal(leadFeRes.json.totalAlerts, 2);
    assert.equal(leadFeRes.json.totalAlertsAll, 2);
  });

  test('GET /api/overview aggregates workspace, monitors, inProgress, and max-4 summaries with linked reportFile across scopes', async () => {
    // 1. scope=all aggregates both instances (current instance first)
    const allRes = await reqJson(baseUrl, '/api/overview?conversationId=conv-frontend-001&scope=all', {
      headers: { 'X-Sidecar-Token': token },
    });
    assert.equal(allRes.status, 200);
    assert.equal(allRes.json.ok, true);
    assert.equal(allRes.json.scope, 'all');
    assert.equal(allRes.json.currentLead, 'frontend');
    assert.equal(allRes.json.totalInProgress, 3);
    assert.equal(allRes.json.totalInProgressAll, 3);
    assert.equal(allRes.json.totalMonitors, 1);
    assert.equal(allRes.json.totalMonitorsAll, 1);
    assert.equal(allRes.json.totalAlerts, 2);
    assert.equal(allRes.json.totalAlertsAll, 2);
    assert.deepEqual(allRes.json.instances.map((i) => i.name), ['frontend', 'backend']);

    const fe = allRes.json.instances[0];
    assert.equal(fe.isCurrent, true);
    assert.equal(fe.owner, 'conv-frontend-001');
    assert.equal(fe.pendingCount, 2);
    assert.equal(fe.inFlightCount, 0);
    assert.equal(fe.snoozedCount, 0);
    assert.equal(typeof fe.stateMtimeMs, 'number');
    assert.equal(fe.workspace, '/workspace/frontend（分支 feat/panel）');
    assert.deepEqual(fe.monitors, ['PR #1042 CI 构建状态']);
    assert.equal(fe.inProgress.length, 2);
    assert.equal(fe.inProgress[0].taskId, 'T3-1');
    assert.equal(fe.inProgress[0].agentId, 'fe-agent-1');
    assert.equal(fe.inProgress[0].modelTier, null);
    assert.equal(fe.inProgress[0].summaryPath, 'reports/T3-1.summary.md');
    assert.equal(fe.inProgress[0].healthStatus, 'ready_to_collect');
    assert.equal(fe.inProgress[0].readySummaryFile, 'reports/T3-1.summary.md');
    assert.equal(typeof fe.inProgress[0].elapsedMs, 'number');
    assert.deepEqual(fe.inProgress[0].dependsOn, []);
    assert.deepEqual(fe.inProgress[0].blockingDeps, []);
    assert.equal(fe.inProgress[1].taskId, 'T3-2');
    assert.equal(fe.inProgress[1].modelTier, 'flash');
    assert.equal(fe.inProgress[1].healthStatus, 'ready_to_collect');
    assert.equal(fe.inProgress[1].readySummaryFile, 'reports/T3-2.summary.md');

    // Watchdog health summary & recentEvents attached per instance
    assert.equal(fe.health.readyToCollectCount, 2);
    assert.equal(fe.health.stalledCount, 0);
    assert.equal(fe.health.blockedCount, 0);
    assert.equal(fe.health.nextReadyCount, 0);
    assert.equal(fe.health.activeCount, 0);
    assert.equal(fe.health.needsAttention, true);
    assert.equal(fe.health.alerts.length, 2);
    assert.ok(Array.isArray(fe.recentEvents));

    // Recent summaries capped at 4, newest first, with matched full reportFile
    assert.equal(fe.recentSummaries.length, 4);
    assert.equal(fe.recentSummaries[0].file, 'T3-1.summary.md');
    assert.equal(fe.recentSummaries[0].reportFile, 'reports/T3-1.md');
    assert.equal(typeof fe.recentSummaries[0].mtimeMs, 'number');
    assert.ok(fe.recentSummaries[0].preview.includes('最新简报 5'));
    assert.equal(fe.recentSummaries[1].file, 'T3-2.summary.md');
    assert.equal(fe.recentSummaries[1].reportFile, null);

    // Linked reportFile is directly readable via /api/file for Quick Look
    const reportFetch = await reqJson(
      baseUrl,
      `/api/file?lead=frontend&path=${encodeURIComponent(fe.recentSummaries[0].reportFile)}`,
      { headers: { 'X-Sidecar-Token': token } },
    );
    assert.equal(reportFetch.status, 200);
    assert.ok(reportFetch.text.includes('根因已定位'));

    // 2. scope=current filters to current instance while keeping *All totals
    const curRes = await reqJson(baseUrl, '/api/overview?conversationId=conv-frontend-001&scope=current', {
      headers: { 'X-Sidecar-Token': token },
    });
    assert.equal(curRes.status, 200);
    assert.equal(curRes.json.scope, 'current');
    assert.deepEqual(curRes.json.instances.map((i) => i.name), ['frontend']);
    assert.equal(curRes.json.totalInProgress, 2);
    assert.equal(curRes.json.totalInProgressAll, 3);
    assert.equal(curRes.json.totalMonitors, 1);
    assert.equal(curRes.json.totalMonitorsAll, 1);
    assert.equal(curRes.json.totalAlerts, 2);
    assert.equal(curRes.json.totalAlertsAll, 2);

    // 3. lead=<name> filters strictly to that instance
    const leadRes = await reqJson(baseUrl, '/api/overview?conversationId=conv-frontend-001&lead=backend', {
      headers: { 'X-Sidecar-Token': token },
    });
    assert.equal(leadRes.status, 200);
    assert.equal(leadRes.json.scope, 'lead');
    assert.deepEqual(leadRes.json.instances.map((i) => i.name), ['backend']);
    assert.equal(leadRes.json.totalInProgress, 1);
    assert.equal(leadRes.json.totalInProgressAll, 3);
    assert.equal(leadRes.json.totalMonitors, 0);
    assert.equal(leadRes.json.totalMonitorsAll, 1);
    assert.equal(leadRes.json.totalAlerts, 0);
    assert.equal(leadRes.json.totalAlertsAll, 2);
    assert.equal(leadRes.json.instances[0].inProgress[0].taskId, 'T9');
    assert.equal(leadRes.json.instances[0].inProgress[0].modelTier, 'flash');
    assert.equal(leadRes.json.instances[0].inProgress[0].healthStatus, 'active');
    assert.equal(leadRes.json.instances[0].health.activeCount, 1);
    assert.equal(leadRes.json.instances[0].health.needsAttention, false);
  });

  test('POST /api/snooze and /api/unsnooze persist in .snooze.json without mutating state.md', async () => {
    const stateFile = join(devLeadHome, 'frontend', 'state.md');
    const stateBefore = readFileSync(stateFile, 'utf-8');

    const snoozeRes = await reqJson(baseUrl, '/api/snooze', {
      method: 'POST',
      headers: { 'X-Sidecar-Token': token },
      body: { leadName: 'frontend', decisionId: 'P1', duration: '1h' },
    });
    assert.equal(snoozeRes.status, 200);
    assert.equal(snoozeRes.json.ok, true);
    assert.ok(snoozeRes.json.untilMs > Date.now() + 50 * 60_000);

    // state.md MUST remain untouched
    assert.equal(readFileSync(stateFile, 'utf-8'), stateBefore);
    assert.equal(existsSync(join(devLeadHome, '.snooze.json')), true);

    // Hidden by default, counted in snoozedCount
    const filtered = await reqJson(baseUrl, '/api/decisions?scope=all', {
      headers: { 'X-Sidecar-Token': token },
    });
    assert.equal(filtered.json.decisions.length, 2);
    assert.equal(filtered.json.snoozedCount, 1);
    assert.ok(!filtered.json.decisions.some((d) => d.key === 'frontend::P1'));

    // Visible when includeSnoozed=1
    const included = await reqJson(baseUrl, '/api/decisions?scope=all&includeSnoozed=1', {
      headers: { 'X-Sidecar-Token': token },
    });
    assert.equal(included.json.decisions.length, 3);

    // Unsnooze restores immediately
    const unsnoozeRes = await reqJson(baseUrl, '/api/unsnooze', {
      method: 'POST',
      headers: { 'X-Sidecar-Token': token },
      body: { leadName: 'frontend', decisionId: 'P1' },
    });
    assert.equal(unsnoozeRes.status, 200);
    assert.equal(unsnoozeRes.json.restoredCount, 1);

    const restored = await reqJson(baseUrl, '/api/decisions?scope=all', {
      headers: { 'X-Sidecar-Token': token },
    });
    assert.equal(restored.json.decisions.length, 3);
    assert.equal(restored.json.snoozedCount, 0);
  });

  test('GET /api/events streams connected + 200ms debounced decisions_updated on state.md change', async () => {
    const url = new URL(`/api/events?token=${encodeURIComponent(token)}`, baseUrl);

    const events = await new Promise((resolvePromise, reject) => {
      const received = [];
      let buf = '';
      let triggeredEdit = false;

      const req = httpRequest(
        {
          hostname: url.hostname,
          port: url.port,
          path: `${url.pathname}${url.search}`,
          method: 'GET',
        },
        (res) => {
          assert.equal(res.statusCode, 200);
          assert.ok(String(res.headers['content-type']).includes('text/event-stream'));

          const timeout = setTimeout(() => {
            req.destroy();
            reject(new Error(`Timed out waiting for SSE events; got: ${JSON.stringify(received)}`));
          }, 4000);

          res.on('data', (chunk) => {
            buf += chunk.toString('utf-8');
            const frames = buf.split('\n\n');
            buf = frames.pop() || '';
            for (const frame of frames) {
              const evMatch = /^event:\s*(.+)$/m.exec(frame);
              if (evMatch) received.push(evMatch[1].trim());
            }

            if (received.includes('connected') && !triggeredEdit) {
              triggeredEdit = true;
              // Trigger a file write inside DEV_LEAD_HOME
              const p = join(devLeadHome, 'backend', 'state.md');
              const cur = readFileSync(p, 'utf-8');
              writeFileSync(p, `${cur}\n`, 'utf-8');
            }

            if (received.includes('decisions_updated')) {
              clearTimeout(timeout);
              req.destroy();
              resolvePromise(received);
            }
          });
        },
      );
      req.on('error', (err) => {
        if (!received.includes('decisions_updated')) reject(err);
      });
      req.end();
    });

    assert.ok(events.includes('connected'));
    assert.ok(events.includes('decisions_updated'));
  });

  test('POST /api/decide resolves owner & projectId, formats message, enforces 5s dedup lock, releases on failure', async () => {
    // 1. Successful structured decision for backend instance
    const res1 = await reqJson(baseUrl, '/api/decide', {
      method: 'POST',
      headers: { 'X-Sidecar-Token': token },
      body: {
        leadName: 'backend',
        decisionId: 'P1',
        title: '数据库连接池上限调整？',
        selectedOption: '调大到 50',
        note: '先压测验证',
      },
    });
    assert.equal(res1.status, 200);
    assert.equal(res1.json.ok, true);
    assert.equal(res1.json.conversationId, 'conv-backend-002');
    assert.equal(res1.json.projectId, 'proj-backend-222');
    assert.equal(res1.json.message, '[拍板 P1 · 数据库连接池上限调整？] 调大到 50；补充：先压测验证');

    const callsAfterFirst = readFileSync(mockLogFile, 'utf-8')
      .trim()
      .split('\n')
      .map((line) => JSON.parse(line));
    assert.equal(callsAfterFirst.length, 2);
    assert.deepEqual(callsAfterFirst[0].args, ['agentapi', 'get-conversation-metadata', 'conv-backend-002']);
    assert.deepEqual(callsAfterFirst[1].args, [
      'agentapi',
      'send-message',
      '--as-user',
      'conv-backend-002',
      '[拍板 P1 · 数据库连接池上限调整？] 调大到 50；补充：先压测验证',
    ]);
    assert.equal(callsAfterFirst[1].projectId, 'proj-backend-222');

    // 2. Immediate duplicate submission within 5s window is rejected with 409 without invoking agentapi
    const dupRes = await reqJson(baseUrl, '/api/decide', {
      method: 'POST',
      headers: { 'X-Sidecar-Token': token },
      body: {
        leadName: 'backend',
        decisionId: 'P1',
        title: '数据库连接池上限调整？',
        selectedOption: '调大到 50',
        note: '先压测验证',
      },
    });
    assert.equal(dupRes.status, 409);
    assert.equal(dupRes.json.duplicate, true);
    const callsAfterDup = readFileSync(mockLogFile, 'utf-8').trim().split('\n');
    assert.equal(callsAfterDup.length, 2, 'Duplicate decision must not invoke agentapi');

    // 3. Simulated transport error returns 502 and releases dedup lock so immediate retry succeeds
    writeFileSync(mockFailFlagFile, '1');
    const failRes = await reqJson(baseUrl, '/api/decide', {
      method: 'POST',
      headers: { 'X-Sidecar-Token': token },
      body: {
        leadName: 'frontend',
        decisionId: 'P2',
        title: '是否升级图标库版本？',
        selectedOption: '升级',
        note: '',
      },
    });
    assert.equal(failRes.status, 502);
    assert.equal(failRes.json.ok, false);

    rmSync(mockFailFlagFile, { force: true });
    const retryRes = await reqJson(baseUrl, '/api/decide', {
      method: 'POST',
      headers: { 'X-Sidecar-Token': token },
      body: {
        leadName: 'frontend',
        decisionId: 'P2',
        title: '是否升级图标库版本？',
        selectedOption: '升级',
        note: '',
      },
    });
    assert.equal(retryRes.status, 200);
    assert.equal(retryRes.json.ok, true);
    assert.equal(retryRes.json.projectId, 'proj-frontend-111');
  });

  test('GET /api/file strictly enforces whitelist, blocks path traversal & symlinks, and serves Range 206', async () => {
    // 1. Whitelisted report inside <lead>/reports/
    const repRes = await reqJson(baseUrl, '/api/file?lead=frontend&path=reports/T3-1.md', {
      headers: { 'X-Sidecar-Token': token },
    });
    assert.equal(repRes.status, 200);
    assert.ok(String(repRes.headers['content-type']).includes('text/markdown'));
    assert.ok(repRes.text.includes('根因已定位'));

    // 2. Whitelisted external video cited in state.md with HTTP Range 206 Partial Content
    const vidUrl = `/api/file?lead=frontend&path=${encodeURIComponent(linkedVideoFile)}&token=${encodeURIComponent(token)}`;
    const rangeRes = await reqJson(baseUrl, vidUrl, {
      headers: { Range: 'bytes=100-249' },
    });
    assert.equal(rangeRes.status, 206);
    assert.equal(rangeRes.headers['accept-ranges'], 'bytes');
    assert.equal(rangeRes.headers['content-type'], 'video/mp4');
    assert.equal(rangeRes.headers['content-range'], `bytes 100-249/${videoBytes.length}`);
    assert.equal(rangeRes.headers['content-length'], '150');
    assert.deepEqual(rangeRes.buffer, videoBytes.subarray(100, 250));

    // Out-of-bounds Range returns 416
    const badRange = await reqJson(baseUrl, vidUrl, {
      headers: { Range: 'bytes=99999-100000' },
    });
    assert.equal(badRange.status, 416);
    assert.equal(badRange.headers['content-range'], `bytes */${videoBytes.length}`);

    // 3. Path traversal blocked with 403
    const travRes = await reqJson(baseUrl, '/api/file?lead=frontend&path=../../../../etc/passwd', {
      headers: { 'X-Sidecar-Token': token },
    });
    assert.equal(travRes.status, 403);

    // 4. Existing external file NOT referenced in state.md blocked with 403
    const unlinkedRes = await reqJson(
      baseUrl,
      `/api/file?lead=frontend&path=${encodeURIComponent(unlinkedSecretFile)}`,
      { headers: { 'X-Sidecar-Token': token } },
    );
    assert.equal(unlinkedRes.status, 403);

    // 5. Symlink inside reports/ escaping outside reports/ blocked with 403
    const symRes = await reqJson(baseUrl, '/api/file?lead=frontend&path=reports/evil-link.txt', {
      headers: { 'X-Sidecar-Token': token },
    });
    assert.equal(symRes.status, 403);

    // 6. Missing file inside reports/ returns 404
    const missingRes = await reqJson(baseUrl, '/api/file?lead=frontend&path=reports/does-not-exist.md', {
      headers: { 'X-Sidecar-Token': token },
    });
    assert.equal(missingRes.status, 404);

    // 7. SVG inside reports/ is served with nosniff and sandbox CSP
    writeFileSync(
      join(devLeadHome, 'frontend', 'reports', 'diagram.svg'),
      '<svg xmlns="http://www.w3.org/2000/svg"></svg>',
      'utf-8',
    );
    const svgRes = await reqJson(baseUrl, '/api/file?lead=frontend&path=reports/diagram.svg', {
      headers: { 'X-Sidecar-Token': token },
    });
    assert.equal(svgRes.status, 200);
    assert.equal(svgRes.headers['x-content-type-options'], 'nosniff');
    assert.ok(String(svgRes.headers['content-security-policy']).includes('sandbox'));
  });

  test('serves modular frontend client assets and performs HttpOnly cookie handoff on standalone browser visit', async () => {
    for (const assetPath of [
      '/client/format.js',
      '/client/store.js',
      '/client/api.js',
      '/client/quicklook.js',
      '/client/renderer.js',
    ]) {
      const res = await reqJson(baseUrl, assetPath);
      assert.equal(res.status, 200, `${assetPath} should return 200`);
      assert.ok(String(res.headers['content-type']).includes('application/javascript'));
      assert.equal(res.headers['x-content-type-options'], 'nosniff');
    }

    // Top-level browser visit with ?token= sets HttpOnly cookie and 302 redirects to clean URL (preserving ?theme=)
    const docRes = await reqJson(baseUrl, `/?token=${encodeURIComponent(token)}&scope=all&theme=dark`, {
      headers: { 'Sec-Fetch-Dest': 'document' },
    });
    assert.equal(docRes.status, 302);
    assert.equal(docRes.headers.location, '/?scope=all&theme=dark');
    const setCookie = String(docRes.headers['set-cookie'] || '');
    assert.ok(setCookie.includes('dev_lead_sidecar_token='));
    assert.ok(setCookie.includes('HttpOnly'));
    assert.ok(setCookie.includes('SameSite=Strict'));

    // Extracted cookie authenticates /api/decisions and /api/overview without header or query token
    const cookiePair = setCookie.split(';')[0];
    const apiViaCookie = await reqJson(baseUrl, '/api/decisions?scope=all', {
      headers: { Cookie: cookiePair },
    });
    assert.equal(apiViaCookie.status, 200);
    assert.equal(apiViaCookie.json.ok, true);

    const overviewViaCookie = await reqJson(baseUrl, '/api/overview?scope=all', {
      headers: { Cookie: cookiePair },
    });
    assert.equal(overviewViaCookie.status, 200);
    assert.equal(overviewViaCookie.json.ok, true);
  });

  test('persists in-flight decisions in .pending-ack.json, supports manual release, and self-heals when state.md removes item', async () => {
    const ackFile = join(devLeadHome, '.pending-ack.json');

    const decRes = await reqJson(baseUrl, '/api/decide', {
      method: 'POST',
      headers: { 'X-Sidecar-Token': token },
      body: {
        leadName: 'frontend',
        decisionId: 'P1',
        title: '修复大文件转存超限提示？',
        selectedOption: '修复并重发 PR',
        note: '',
      },
    });
    assert.equal(decRes.status, 200);
    assert.equal(existsSync(ackFile), true);

    // frontend::P1 is now in inFlightItems and hidden from active decisions (even across reloads!)
    const afterDec = await reqJson(baseUrl, '/api/decisions?scope=all', {
      headers: { 'X-Sidecar-Token': token },
    });
    assert.ok(!afterDec.json.decisions.some((d) => d.key === 'frontend::P1'));
    assert.ok(afterDec.json.inFlightItems.some((d) => d.key === 'frontend::P1'));

    // Manual release via /api/pending-ack/clear restores item back to active queue
    const clearRes = await reqJson(baseUrl, '/api/pending-ack/clear', {
      method: 'POST',
      headers: { 'X-Sidecar-Token': token },
      body: { key: 'frontend::P1' },
    });
    assert.equal(clearRes.status, 200);
    assert.equal(clearRes.json.clearedCount, 1);

    const afterClear = await reqJson(baseUrl, '/api/decisions?scope=all', {
      headers: { 'X-Sidecar-Token': token },
    });
    assert.ok(afterClear.json.decisions.some((d) => d.key === 'frontend::P1'));
    assert.ok(!afterClear.json.inFlightItems.some((d) => d.key === 'frontend::P1'));

    // Self-healing reconciliation: backend::P1 was decided earlier; removing it from backend/state.md prunes .pending-ack.json
    const backendState = join(devLeadHome, 'backend', 'state.md');
    writeFileSync(backendState, '# backend\n\n## 待拍板\n- （无）\n', 'utf-8');
    const afterAgentDigested = await reqJson(baseUrl, '/api/decisions?scope=all', {
      headers: { 'X-Sidecar-Token': token },
    });
    assert.ok(!afterAgentDigested.json.inFlightItems.some((d) => d.key === 'backend::P1'));
    const persisted = JSON.parse(readFileSync(ackFile, 'utf-8'));
    assert.equal(Object.hasOwn(persisted, 'backend::P1'), false);

    // Emptied single-lead scope=lead must still report otherInstancesPendingCount (1 actionable: frontend::P1; frontend::P2 is in-flight)
    const emptyLeadRes = await reqJson(baseUrl, '/api/decisions?lead=backend', {
      headers: { 'X-Sidecar-Token': token },
    });
    assert.equal(emptyLeadRes.status, 200);
    assert.equal(emptyLeadRes.json.scope, 'lead');
    assert.equal(emptyLeadRes.json.decisions.length, 0);
    assert.equal(emptyLeadRes.json.otherInstancesPendingCount, 1);
    assert.equal(emptyLeadRes.json.totalPendingAll, 1);
  });

  test('writes decision_sent / decision_snoozed / ack_cleared to events.jsonl and exposes recentEvents in /api/overview', async () => {
    const feEvents = readRecentAuditEvents(devLeadHome, 'frontend', { limit: 20 });
    const feTypes = feEvents.map((e) => e.type);
    assert.ok(feTypes.includes('decision_snoozed'), `expected decision_snoozed in ${JSON.stringify(feTypes)}`);
    assert.ok(feTypes.includes('decision_sent'), `expected decision_sent in ${JSON.stringify(feTypes)}`);
    assert.ok(feTypes.includes('ack_cleared'), `expected ack_cleared in ${JSON.stringify(feTypes)}`);

    const beEvents = readRecentAuditEvents(devLeadHome, 'backend', { limit: 20 });
    assert.ok(beEvents.some((e) => e.type === 'decision_sent' && e.decisionId === 'P1'));

    const overviewRes = await reqJson(baseUrl, '/api/overview?lead=frontend', {
      headers: { 'X-Sidecar-Token': token },
    });
    assert.equal(overviewRes.status, 200);
    const feOverview = overviewRes.json.instances[0];
    assert.ok(Array.isArray(feOverview.recentEvents));
    assert.ok(feOverview.recentEvents.length >= 3 && feOverview.recentEvents.length <= 6);
    assert.equal(feOverview.recentEvents[0].type, 'ack_cleared');
  });

  test('GET /api/update/status and POST /api/update/apply degrade cleanly when .install-meta.json is absent', async () => {
    const statusRes = await reqJson(baseUrl, '/api/update/status?force=1', {
      headers: { 'X-Sidecar-Token': token },
    });
    assert.equal(statusRes.status, 200);
    assert.equal(statusRes.json.ok, true);
    assert.equal(statusRes.json.skipped, true);
    assert.equal(statusRes.json.status, 'skipped_no_meta');

    const applyRes = await reqJson(baseUrl, '/api/update/apply', {
      method: 'POST',
      headers: { 'X-Sidecar-Token': token },
      body: {},
    });
    assert.equal(applyRes.status, 409);
    assert.equal(applyRes.json.ok, false);
    assert.equal(applyRes.json.status, 'skipped_no_meta');
    assert.ok(String(applyRes.json.error).includes('未找到安装元信息'));
  });
});

describe('server.mjs — /api/update/status, /api/update/apply & SSE update_available end-to-end', () => {
  test('detects upstream release, broadcasts SSE update_available, blocks dirty tree with 409 Chinese error, and applies cleanly', async () => {
    const root = mkdtempSync(join(tmpdir(), 'dev-lead-panel-update-e2e-'));
    const bareOrigin = join(root, 'origin.git');
    const upstreamDir = join(root, 'upstream');
    const localRepo = join(root, 'local');
    const fakeHome = join(root, 'home');
    const devLeadHome = join(fakeHome, '.local', 'share', 'dev-lead');
    mkdirSync(bareOrigin, { recursive: true });
    mkdirSync(upstreamDir, { recursive: true });
    mkdirSync(fakeHome, { recursive: true });

    const runGit = (cwd, args) =>
      execFileSync('git', ['-C', cwd, ...args], {
        encoding: 'utf-8',
        env: { ...process.env, GIT_TERMINAL_PROMPT: '0' },
      }).trim();
    const runCommit = (cwd, msg) =>
      execFileSync(
        'git',
        ['-C', cwd, '-c', 'user.name=DevLead Test', '-c', 'user.email=test@devlead.local', 'commit', '-m', msg],
        {
          encoding: 'utf-8',
          env: { ...process.env, GIT_TERMINAL_PROMPT: '0' },
        },
      ).trim();

    let started = null;
    const savedAutoUpdate = process.env.DEV_LEAD_AUTO_UPDATE;
    try {
      delete process.env.DEV_LEAD_AUTO_UPDATE;

      // Build minimal installable repo fixture with bare local origin (zero external network)
      runGit(bareOrigin, ['init', '--bare', '--initial-branch=main']);
      runGit(upstreamDir, ['init', '-b', 'main']);
      mkdirSync(join(upstreamDir, 'skills', 'dev-lead'), { recursive: true });
      mkdirSync(join(upstreamDir, 'hooks'), { recursive: true });
      mkdirSync(join(upstreamDir, 'plugins', 'dev-lead-panel', 'sidecars', 'panel'), { recursive: true });
      copyFileSync(join(REPO_ROOT, 'install.sh'), join(upstreamDir, 'install.sh'));
      chmodSync(join(upstreamDir, 'install.sh'), 0o755);
      writeFileSync(join(upstreamDir, 'skills', 'dev-lead', 'SKILL.md'), '# dev-lead\n', 'utf-8');
      writeFileSync(join(upstreamDir, 'hooks', 'dev-lead-hook.py'), '#!/usr/bin/env python3\nprint("{}")\n', 'utf-8');
      chmodSync(join(upstreamDir, 'hooks', 'dev-lead-hook.py'), 0o755);
      writeFileSync(
        join(upstreamDir, 'plugins', 'dev-lead-panel', 'plugin.json'),
        `${JSON.stringify({ name: 'dev-lead-panel', version: '0.3.0' }, null, 2)}\n`,
        'utf-8',
      );
      writeFileSync(
        join(upstreamDir, 'plugins', 'dev-lead-panel', 'sidecars', 'panel', 'server.mjs'),
        '#!/usr/bin/env node\nexport const VERSION = "0.3.0";\n',
        'utf-8',
      );
      runGit(upstreamDir, ['add', '.']);
      runCommit(upstreamDir, 'chore: initial 0.3.0');
      runGit(upstreamDir, ['remote', 'add', 'origin', bareOrigin]);
      runGit(upstreamDir, ['push', '-u', 'origin', 'main']);

      execFileSync('git', ['clone', '--quiet', bareOrigin, localRepo], { encoding: 'utf-8' });
      const installEnv = { ...process.env, HOME: fakeHome, DEV_LEAD_HOME: devLeadHome };
      delete installEnv.ANTIGRAVITY_CONFIG_DIR;
      delete installEnv.DEV_LEAD_SKILL_DIR;
      delete installEnv.DEV_LEAD_LINK_ALL_CLIENTS;
      delete installEnv.DEV_LEAD_LINK_PLUGIN;
      execFileSync('bash', [join(localRepo, 'install.sh')], { cwd: localRepo, env: installEnv, encoding: 'utf-8' });

      // Push upstream 0.4.0 release
      writeFileSync(
        join(upstreamDir, 'plugins', 'dev-lead-panel', 'plugin.json'),
        `${JSON.stringify({ name: 'dev-lead-panel', version: '0.4.0' }, null, 2)}\n`,
        'utf-8',
      );
      runGit(upstreamDir, ['add', '.']);
      runCommit(upstreamDir, 'release: v0.4.0');
      runGit(upstreamDir, ['push', '--quiet', 'origin', 'main']);
      const commitV4 = runGit(upstreamDir, ['rev-parse', 'HEAD']);

      const apiToken = 'update-e2e-secret-token';
      let restartCalledWith = null;
      let resolveRestart;
      const restartPromise = new Promise((r) => {
        resolveRestart = r;
      });

      started = startServer({
        devLeadHome,
        uiToken: apiToken,
        port: 0,
        registerSignals: false,
        exitOnShutdown: false,
        autoUpdateInitialDelayMs: 600_000,
        autoUpdateRestartDelayMs: 60,
        onBeforeRestart(res) {
          restartCalledWith = res;
          resolveRestart();
        },
      });

      await new Promise((resolveListening) => {
        if (started.server.listening) resolveListening();
        else started.server.once('listening', resolveListening);
      });
      const port = started.server.address().port;
      const urlBase = `http://127.0.0.1:${port}`;

      // 1. /health reports updateMode
      const health = await reqJson(urlBase, '/health');
      assert.equal(health.status, 200);
      assert.equal(health.json.updateMode, 'notify');

      // 2. GET /api/update/status?force=1 detects v0.4.0 release
      const st = await reqJson(urlBase, '/api/update/status?force=1', {
        headers: { 'X-Sidecar-Token': apiToken },
      });
      assert.equal(st.status, 200);
      assert.equal(st.json.ok, true);
      assert.equal(st.json.available, true);
      assert.equal(st.json.status, 'update_available');
      assert.equal(st.json.behindCount, 1);
      assert.equal(st.json.remoteVersion, '0.4.0');
      assert.equal(st.json.remoteCommit, commitV4);

      // 3. Background scheduler checkNow broadcasts SSE event: update_available
      const ssePayload = await new Promise((resolveSse, rejectSse) => {
        const sseUrl = new URL(`/api/events?token=${encodeURIComponent(apiToken)}`, urlBase);
        let buf = '';
        let triggered = false;
        const req = httpRequest(
          { hostname: sseUrl.hostname, port: sseUrl.port, path: `${sseUrl.pathname}${sseUrl.search}`, method: 'GET' },
          (res) => {
            const timeout = setTimeout(() => {
              req.destroy();
              rejectSse(new Error('Timed out waiting for update_available SSE event'));
            }, 4000);

            res.on('data', (chunk) => {
              buf += chunk.toString('utf-8');
              const frames = buf.split('\n\n');
              buf = frames.pop() || '';
              for (const frame of frames) {
                const evMatch = /^event:\s*(.+)$/m.exec(frame);
                const dataMatch = /^data:\s*(.+)$/m.exec(frame);
                const ev = evMatch ? evMatch[1].trim() : '';
                if (ev === 'connected' && !triggered) {
                  triggered = true;
                  started.updateScheduler.checkNow({ force: true });
                }
                if (ev === 'update_available' && dataMatch) {
                  clearTimeout(timeout);
                  req.destroy();
                  resolveSse(JSON.parse(dataMatch[1]));
                  return;
                }
              }
            });
          },
        );
        req.on('error', rejectSse);
        req.end();
      });
      assert.equal(ssePayload.available, true);
      assert.equal(ssePayload.remoteVersion, '0.4.0');
      assert.equal(ssePayload.behindCount, 1);

      // 4. Dirty working tree causes POST /api/update/apply to return 409 with clear Chinese error
      const dirtyFile = join(localRepo, 'DIRTY_WIP.txt');
      writeFileSync(dirtyFile, 'uncommitted\n', 'utf-8');
      const dirtyRes = await reqJson(urlBase, '/api/update/apply', {
        method: 'POST',
        headers: { 'X-Sidecar-Token': apiToken },
        body: {},
      });
      assert.equal(dirtyRes.status, 409);
      assert.equal(dirtyRes.json.ok, false);
      assert.equal(dirtyRes.json.status, 'skipped_dirty');
      assert.ok(String(dirtyRes.json.error).includes('未提交改动'));
      rmSync(dirtyFile, { force: true });

      // 5. Clean working tree applies update cleanly and invokes onBeforeRestart
      const applyRes = await reqJson(urlBase, '/api/update/apply', {
        method: 'POST',
        headers: { 'X-Sidecar-Token': apiToken },
        body: {},
      });
      assert.equal(applyRes.status, 200);
      assert.equal(applyRes.json.ok, true);
      assert.equal(applyRes.json.status, 'updated');
      assert.equal(applyRes.json.toVersion, '0.4.0');
      assert.equal(applyRes.json.toCommit, commitV4);
      assert.equal(applyRes.json.restartRecommended, true);

      await restartPromise;
      assert.ok(restartCalledWith);
      assert.equal(restartCalledWith.toCommit, commitV4);
    } finally {
      if (savedAutoUpdate === undefined) delete process.env.DEV_LEAD_AUTO_UPDATE;
      else process.env.DEV_LEAD_AUTO_UPDATE = savedAutoUpdate;
      started?.shutdown();
      rmSync(root, { recursive: true, force: true });
    }
  });
});

describe('parser.mjs, decisions-service & watcher — scope & role (meta/lead) metadata and registry.json ignore', () => {
  test('parses scope & role (ignoring placeholders) and exposes them via /api/decisions and /api/overview while ignoring registry.json', async () => {
    const parsedMeta = parseStateMarkdown(
      [
        '# 总管 — 研发总控',
        '专属前缀：🐱总管',
        '角色：meta',
        '负责范围：统筹各产品线大管家进度、跨仓协作与版本节奏',
        '更新时间：2026-12-25 03:50',
        '',
        '## 进行中',
        '- （无）',
        '',
        '## 待拍板',
        '- （无）',
      ].join('\n'),
    );
    assert.equal(parsedMeta.role, 'meta');
    assert.equal(parsedMeta.scope, '统筹各产品线大管家进度、跨仓协作与版本节奏');

    const parsedPlaceholder = parseStateMarkdown(
      [
        '# 新实例',
        '负责范围：（待补充，一句说明本大管家职责边界）',
        '## 进行中',
        '- （无）',
      ].join('\n'),
    );
    assert.equal(parsedPlaceholder.role, 'lead');
    assert.equal(parsedPlaceholder.scope, '');

    const parsedEnglish = parseStateMarkdown(
      [
        '# api-lead',
        'role: META',
        'scope: `Payments API & billing webhooks`',
        '## 待拍板',
        '- （无）',
      ].join('\n'),
    );
    assert.equal(parsedEnglish.role, 'meta');
    assert.equal(parsedEnglish.scope, 'Payments API & billing webhooks');

    const root = mkdtempSync(join(tmpdir(), 'dev-lead-scope-role-'));
    const token = 'scope-role-token-123';
    let started = null;
    let watcher = null;

    try {
      mkdirSync(join(root, 'hq'), { recursive: true });
      writeFileSync(join(root, 'hq', '.owner'), 'conv-hq-001\n', 'utf-8');
      writeFileSync(
        join(root, 'hq', 'state.md'),
        [
          '# hq',
          '角色：meta',
          '负责范围：跨仓发版总控与每日阻塞巡检',
          '更新时间：2026-12-25 03:52',
          '',
          '## 进行中',
          '- **T1** 汇总本周发布清单',
          '',
          '## 待拍板',
          '- （无）',
        ].join('\n'),
        'utf-8',
      );

      mkdirSync(join(root, 'worker-a'), { recursive: true });
      writeFileSync(join(root, 'worker-a', '.owner'), 'conv-worker-a\n', 'utf-8');
      writeFileSync(
        join(root, 'worker-a', 'state.md'),
        [
          '# worker-a',
          '负责范围：（待补充，一句说明本大管家职责边界）',
          '更新时间：2026-12-25 03:52',
          '',
          '## 待拍板',
          '- （无）',
        ].join('\n'),
        'utf-8',
      );

      const scanned = scanDevLeadHome(root);
      const scannedHq = scanned.find((i) => i.name === 'hq');
      const scannedWorker = scanned.find((i) => i.name === 'worker-a');
      assert.equal(scannedHq.role, 'meta');
      assert.equal(scannedHq.scope, '跨仓发版总控与每日阻塞巡检');
      assert.equal(scannedWorker.role, 'lead');
      assert.equal(scannedWorker.scope, '');

      // Verify watcher ignores registry.json writes (no SSE echo)
      let watchEvents = 0;
      watcher = createDirectoryWatcher(
        root,
        () => {
          watchEvents += 1;
        },
        { debounceMs: 40, forceNonRecursive: true },
      );
      writeFileSync(join(root, 'registry.json'), '{"version":1,"instances":[]}\n', 'utf-8');
      await new Promise((r) => setTimeout(r, 120));
      assert.equal(watchEvents, 0, 'registry.json writes must not trigger directory watcher events');

      // Verify /api/decisions & /api/overview expose scope and role
      started = startServer({
        devLeadHome: root,
        uiToken: token,
        port: 0,
        enableAutoUpdate: false,
        registerSignals: false,
        exitOnShutdown: false,
      });
      await new Promise((r) => started.server.once('listening', r));
      const { port } = started.server.address();
      const baseUrl = `http://127.0.0.1:${port}`;
      const headers = { 'X-Sidecar-Token': token };

      const decRes = await reqJson(baseUrl, '/api/decisions?scope=all', { headers });
      assert.equal(decRes.status, 200);
      const decHq = decRes.json.instances.find((i) => i.name === 'hq');
      const decWorker = decRes.json.instances.find((i) => i.name === 'worker-a');
      assert.equal(decHq.role, 'meta');
      assert.equal(decHq.scope, '跨仓发版总控与每日阻塞巡检');
      assert.equal(decWorker.role, 'lead');
      assert.equal(decWorker.scope, '');

      const ovRes = await reqJson(baseUrl, '/api/overview?scope=all', { headers });
      assert.equal(ovRes.status, 200);
      const ovHq = ovRes.json.instances.find((i) => i.name === 'hq');
      const ovWorker = ovRes.json.instances.find((i) => i.name === 'worker-a');
      assert.equal(ovHq.role, 'meta');
      assert.equal(ovHq.scope, '跨仓发版总控与每日阻塞巡检');
      assert.equal(ovWorker.role, 'lead');
      assert.equal(ovWorker.scope, '');
    } finally {
      watcher?.close();
      started?.shutdown();
      rmSync(root, { recursive: true, force: true });
    }
  });
});

