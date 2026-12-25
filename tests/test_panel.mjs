/**
 * End-to-end Node test suite for the ultra-thin SQLite-backed dev-lead-panel gateway:
 *   - kernel-client.mjs (pure read-only GETs never mutate disk, legacy v0.4.0 migration)
 *   - rev-watcher.mjs (single-file .rev + preferences.md watcher, zero echo)
 *   - server.mjs + router.mjs + api-handlers.mjs + security.mjs (all API routes,
 *     /api/decide & /api/decision, /api/snooze & /api/unsnooze, /api/pending-ack/clear,
 *     /api/state, /api/file whitelist + Range 206 + SVG sandbox CSP, Token/Cookie 302,
 *     SSE state_changed on .rev bump, and /api/update/* end-to-end).
 */

import assert from 'node:assert/strict';
import { execFileSync, spawn } from 'node:child_process';
import {
  chmodSync,
  copyFileSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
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

import { createKernelClient, hasLegacyStateFiles } from '../plugins/dev-lead-panel/sidecars/panel/lib/infra/kernel-client.mjs';
import { createRevWatcher } from '../plugins/dev-lead-panel/sidecars/panel/lib/infra/rev-watcher.mjs';
import { computeSnoozeUntilMs, formatDecisionMessage, startServer } from '../plugins/dev-lead-panel/sidecars/panel/server.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = resolve(__dirname, '..');
const SERVER_PATH = join(REPO_ROOT, 'plugins', 'dev-lead-panel', 'sidecars', 'panel', 'server.mjs');
const CORE_CLI = join(REPO_ROOT, 'core', 'cli.py');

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
      { hostname: url.hostname, port: url.port, path: `${url.pathname}${url.search}`, method, headers: reqHeaders },
      (res) => {
        const chunks = [];
        res.on('data', (c) => chunks.push(c));
        res.on('end', () => {
          const buf = Buffer.concat(chunks);
          let json = null;
          try { json = JSON.parse(buf.toString('utf-8')); } catch { json = null; }
          resolvePromise({ status: res.statusCode, headers: res.headers, buffer: buf, text: buf.toString('utf-8'), json });
        });
      },
    );
    req.on('error', reject);
    if (payload !== null) req.write(payload);
    req.end();
  });
}

function runKernelCli(devLeadHome, args) {
  return JSON.parse(
    execFileSync('python3', [CORE_CLI, `--home=${devLeadHome}`, ...args], { encoding: 'utf-8' }),
  );
}

describe('runtime-utils & kernel-client.mjs — formatting, pure read-only GETs, and error propagation', () => {
  test('formatDecisionMessage and computeSnoozeUntilMs produce expected outputs', () => {
    assert.equal(
      formatDecisionMessage({ decisionId: 'P1', title: '修复超限提示？', selectedOption: '修复并重发 PR', note: '先补单测再提' }),
      '[拍板 P1 · 修复超限提示？] 修复并重发 PR；补充：先补单测再提',
    );
    assert.equal(
      formatDecisionMessage({ decisionId: 'P2', title: '安装目标', selectedOption: '', note: '先发测试环境' }),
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

  test('pure read snapshot calls NEVER create dev-lead.db or modify disk on empty home', async () => {
    const tmp = mkdtempSync(join(tmpdir(), 'dev-lead-ro-get-'));
    try {
      const client = createKernelClient({ devLeadHome: tmp });
      assert.equal(hasLegacyStateFiles(tmp), false);

      const decSnap = await client.getDecisionsSnapshot({ scope: 'all' });
      assert.equal(decSnap.ok, true);
      assert.deepEqual(decSnap.instances, []);
      assert.deepEqual(decSnap.decisions, []);

      const ovSnap = await client.getOverviewSnapshot({ scope: 'all' });
      assert.equal(ovSnap.ok, true);
      assert.deepEqual(ovSnap.instances, []);

      // Directory MUST remain completely empty — GET never writes to disk!
      assert.deepEqual(readdirSync(tmp), []);
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }
  });
});

describe('rev-watcher.mjs — single-file .rev + preferences.md watcher without blacklist echo', () => {
  test('emits only on .rev / preferences.md changes and ignores unrelated files completely', async () => {
    const tmp = mkdtempSync(join(tmpdir(), 'dev-lead-rev-watch-'));
    const events = [];
    const watcher = createRevWatcher(tmp, (ev) => events.push(ev), { debounceMs: 30, pollIntervalMs: 120 });
    try {
      // Unrelated runtime / DB / lock / registry files MUST NOT emit any event
      writeFileSync(join(tmp, 'dev-lead.db-wal'), 'wal-bytes', 'utf-8');
      writeFileSync(join(tmp, '.panel-url'), 'http://127.0.0.1:9999\n', 'utf-8');
      writeFileSync(join(tmp, '.update-check.json'), '{}\n', 'utf-8');
      writeFileSync(join(tmp, 'registry.json'), '{}\n', 'utf-8');
      writeFileSync(join(tmp, '.lock'), '', 'utf-8');
      await new Promise((r) => setTimeout(r, 180));
      assert.equal(events.length, 0);

      // .rev bump triggers state_changed reason='rev'
      writeFileSync(join(tmp, '.rev'), '1\n', 'utf-8');
      await new Promise((r) => setTimeout(r, 180));
      assert.ok(events.some((e) => e.reason === 'rev' && e.rev === '1'), `expected rev=1 event, got ${JSON.stringify(events)}`);
      assert.equal(watcher.getRev(), '1');

      // Writing identical .rev value does NOT re-emit
      const countAfterFirst = events.length;
      writeFileSync(join(tmp, '.rev'), '1\n', 'utf-8');
      await new Promise((r) => setTimeout(r, 180));
      assert.equal(events.length, countAfterFirst);

      // preferences.md edit triggers reason='preferences'
      writeFileSync(join(tmp, 'preferences.md'), '- 自动更新：notify\n', 'utf-8');
      await new Promise((r) => setTimeout(r, 180));
      assert.ok(events.some((e) => e.reason === 'preferences'), `expected preferences event, got ${JSON.stringify(events)}`);
    } finally {
      watcher.close();
      rmSync(tmp, { recursive: true, force: true });
    }
  });
});

describe('server.mjs — full HTTP, SQLite WAL migration, SSE .rev, Snooze, Decide & File Whitelist integration', () => {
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

    // Seed legacy v0.4.0 fixture (state.md + .owner + reports) to verify automatic migration on startup!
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
        '角色：meta',
        '负责范围：前端工作台与总控调度',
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
appendFileSync(${JSON.stringify(mockLogFile)}, JSON.stringify({ args, projectId: process.env.ANTIGRAVITY_PROJECT_ID || '' }) + '\\n');
if (args[0] === 'agentapi' && args[1] === 'get-conversation-metadata') {
  const pid = args[2] === 'conv-backend-002' ? 'proj-backend-222' : 'proj-frontend-111';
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
process.exit(1);
`,
      'utf-8',
    );
    chmodSync(mockExe, 0o755);

    proc = spawn('node', [SERVER_PATH], {
      env: {
        ...process.env,
        DEV_LEAD_HOME: devLeadHome,
        DEV_LEAD_INBOX_FALLBACK: '0',
        ANTIGRAVITY_SIDECAR_WEB_PORT: '0',
        ANTIGRAVITY_SIDECAR_UI_TOKEN: token,
        ANTIGRAVITY_AGENTAPI_EXE: mockExe,
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    });

    const panelUrlPath = join(devLeadHome, '.panel-url');
    const deadline = Date.now() + 8000;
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
        setTimeout(() => { if (proc.exitCode === null) proc.kill('SIGKILL'); resolveExit(); }, 3000);
      });
    }
    assert.equal(existsSync(join(devLeadHome, '.panel-url')), false, '.panel-url should be cleaned up on shutdown');
    rmSync(tmpDir, { recursive: true, force: true });
  });

  test('auto-migrates legacy v0.4.0 state.md to SQLite WAL and serves all modular static CSS/JS assets', async () => {
    assert.equal(existsSync(join(devLeadHome, 'dev-lead.db')), true, 'dev-lead.db should be auto-migrated on startup');
    assert.equal(statSync(join(devLeadHome, '.panel-url')).mode & 0o777, 0o600);

    const health = await reqJson(baseUrl, '/health');
    assert.equal(health.status, 200);
    assert.equal(health.json.ok, true);
    assert.equal(health.json.tokenRequired, true);

    const expectedAssets = [
      ['/', 'text/html'],
      ['/app.js', 'application/javascript'],
      ['/preload.js', 'application/javascript'],
      ['/favicon.svg', 'image/svg+xml'],
      ['/styles/tokens.css', 'text/css'],
      ['/styles/topbar.css', 'text/css'],
      ['/styles/popovers.css', 'text/css'],
      ['/styles/layout.css', 'text/css'],
      ['/styles/quicklook.css', 'text/css'],
      ['/styles/decision.css', 'text/css'],
      ['/styles/composer.css', 'text/css'],
      ['/styles/feedback.css', 'text/css'],
      ['/styles/overview.css', 'text/css'],
      ['/styles/overview-details.css', 'text/css'],
      ['/client/markdown.js', 'application/javascript'],
      ['/client/format.js', 'application/javascript'],
      ['/client/theme.js', 'application/javascript'],
      ['/client/store.js', 'application/javascript'],
      ['/client/api.js', 'application/javascript'],
      ['/client/quicklook.js', 'application/javascript'],
      ['/client/render-shared.js', 'application/javascript'],
      ['/client/render-chrome.js', 'application/javascript'],
      ['/client/render-queue.js', 'application/javascript'],
      ['/client/render-decision.js', 'application/javascript'],
      ['/client/render-overview.js', 'application/javascript'],
      ['/client/renderer.js', 'application/javascript'],
      ['/client/theme-sync.js', 'application/javascript'],
      ['/client/popovers.js', 'application/javascript'],
      ['/client/update-controller.js', 'application/javascript'],
      ['/client/keyboard.js', 'application/javascript'],
    ];
    for (const [assetPath, expectedMime] of expectedAssets) {
      const res = await reqJson(baseUrl, assetPath);
      assert.equal(res.status, 200, `${assetPath} should return 200`);
      assert.ok(String(res.headers['content-type']).includes(expectedMime));
      assert.equal(res.headers['x-content-type-options'], 'nosniff');
    }
    assert.equal((await reqJson(baseUrl, '/favicon.ico')).status, 204);
  });

  test('enforces Token/HttpOnly Cookie auth with 302 query-token stripping across all protected API routes', async () => {
    for (const [method, path, body] of [
      ['GET', '/api/decisions', null],
      ['GET', '/api/overview', null],
      ['GET', '/api/state', null],
      ['GET', '/api/events', null],
      ['GET', '/api/update/status', null],
      ['POST', '/api/update/apply', {}],
      ['GET', '/api/file?lead=frontend&path=reports/T3-1.md', null],
      ['POST', '/api/snooze', { leadName: 'frontend', decisionId: 'P1', duration: '15m' }],
      ['POST', '/api/unsnooze', { all: true }],
      ['POST', '/api/pending-ack/clear', { all: true }],
      ['POST', '/api/decide', { leadName: 'frontend', decisionId: 'P1', selectedOption: '暂不修改' }],
      ['POST', '/api/decision', { leadName: 'frontend', decisionId: 'P1', selectedOption: '暂不修改' }],
    ]) {
      assert.equal((await reqJson(baseUrl, path, { method, body })).status, 401, `${method} ${path} must reject missing token`);
      assert.equal(
        (await reqJson(baseUrl, path, { method, headers: { 'X-Sidecar-Token': 'wrong-secret' }, body })).status,
        401,
        `${method} ${path} must reject invalid token`,
      );
    }

    const docRes = await reqJson(baseUrl, `/?token=${encodeURIComponent(token)}&scope=all&theme=dark`, {
      headers: { 'Sec-Fetch-Dest': 'document' },
    });
    assert.equal(docRes.status, 302);
    assert.equal(docRes.headers.location, '/?scope=all&theme=dark');
    const setCookie = String(docRes.headers['set-cookie'] || '');
    assert.ok(setCookie.includes('dev_lead_sidecar_token='));
    assert.ok(setCookie.includes('HttpOnly'));
    assert.ok(setCookie.includes('SameSite=Strict'));

    const cookiePair = setCookie.split(';')[0];
    assert.equal((await reqJson(baseUrl, '/api/decisions?scope=all', { headers: { Cookie: cookiePair } })).status, 200);
    assert.equal((await reqJson(baseUrl, '/api/overview?scope=all', { headers: { Cookie: cookiePair } })).status, 200);
  });

  test('GET /api/decisions, /api/overview, and /api/state serve SQLite snapshots with 100% v0.4.0 compatibility', async () => {
    const auth = { 'X-Sidecar-Token': token };

    const allDec = await reqJson(baseUrl, '/api/decisions?conversationId=conv-frontend-001&scope=all', { headers: auth });
    assert.equal(allDec.status, 200);
    assert.equal(allDec.json.currentLead, 'frontend');
    assert.deepEqual(allDec.json.decisions.map((d) => d.key), ['frontend::P1', 'backend::P1', 'frontend::P2']);
    assert.equal(allDec.json.totalInProgress, 3);
    assert.equal(allDec.json.totalAlerts, 2);
    const feMeta = allDec.json.instances.find((i) => i.name === 'frontend');
    assert.equal(feMeta.role, 'meta');
    assert.equal(feMeta.scope, '前端工作台与总控调度');
    assert.equal(feMeta.alertCount, 2);

    const curDec = await reqJson(baseUrl, '/api/decisions?conversationId=conv-frontend-001&scope=current', { headers: auth });
    assert.deepEqual(curDec.json.decisions.map((d) => d.key), ['frontend::P1', 'frontend::P2']);
    assert.equal(curDec.json.otherInstancesPendingCount, 1);

    const ov = await reqJson(baseUrl, '/api/overview?conversationId=conv-frontend-001&scope=all', { headers: auth });
    assert.equal(ov.status, 200);
    assert.equal(ov.json.totalInProgress, 3);
    assert.equal(ov.json.totalMonitors, 1);
    assert.equal(ov.json.totalAlerts, 2);
    assert.deepEqual(ov.json.instances.map((i) => i.name), ['frontend', 'backend']);
    const feOv = ov.json.instances[0];
    assert.equal(feOv.recentSummaries.length, 4);
    assert.equal(feOv.recentSummaries[0].file, 'T3-1.summary.md');
    assert.equal(feOv.recentSummaries[0].reportFile, 'reports/T3-1.md');
    assert.equal(feOv.health.readyToCollectCount, 2);
    assert.equal(feOv.inProgress[0].healthStatus, 'ready_to_collect');

    const st = await reqJson(baseUrl, '/api/state?conversationId=conv-frontend-001', { headers: auth });
    assert.equal(st.status, 200);
    assert.equal(st.json.matchedInstance, 'frontend');
    assert.equal(st.json.matchSource, 'owner');
    assert.equal(st.json.state.decisions.length, 2);
    assert.equal(st.json.state.pendingDecisions.length, 2);
  });

  test('POST /api/snooze, /api/unsnooze, /api/decision, /api/decide, and /api/pending-ack/clear persist in SQLite WAL', async () => {
    const auth = { 'X-Sidecar-Token': token };

    // 1. Snooze & unsnooze via SQLite (never writes legacy .snooze.json)
    const sn = await reqJson(baseUrl, '/api/snooze', {
      method: 'POST',
      headers: auth,
      body: { leadName: 'frontend', decisionId: 'P1', duration: '1h' },
    });
    assert.equal(sn.status, 200);
    assert.ok(sn.json.untilMs > Date.now() + 50 * 60_000);
    assert.equal(existsSync(join(devLeadHome, '.snooze.json')), false, 'Must persist in SQLite, not .snooze.json');

    const afterSn = await reqJson(baseUrl, '/api/decisions?scope=all', { headers: auth });
    assert.equal(afterSn.json.snoozedCount, 1);
    assert.ok(!afterSn.json.decisions.some((d) => d.key === 'frontend::P1'));

    const unsn = await reqJson(baseUrl, '/api/unsnooze', {
      method: 'POST',
      headers: auth,
      body: { leadName: 'frontend', decisionId: 'P1' },
    });
    assert.equal(unsn.status, 200);
    assert.equal(unsn.json.restoredCount, 1);

    // 2. POST /api/decision alias + 5s dedup lock + failure lock release
    const dec1 = await reqJson(baseUrl, '/api/decision', {
      method: 'POST',
      headers: auth,
      body: { leadName: 'backend', decisionId: 'P1', title: '数据库连接池上限调整？', selectedOption: '调大到 50', note: '先压测验证' },
    });
    assert.equal(dec1.status, 200);
    assert.equal(dec1.json.projectId, 'proj-backend-222');
    assert.equal(dec1.json.message, '[拍板 P1 · 数据库连接池上限调整？] 调大到 50；补充：先压测验证');
    assert.equal(existsSync(join(devLeadHome, '.pending-ack.json')), false, 'Must persist in SQLite, not .pending-ack.json');

    const dup = await reqJson(baseUrl, '/api/decide', {
      method: 'POST',
      headers: auth,
      body: { leadName: 'backend', decisionId: 'P1', selectedOption: '调大到 50' },
    });
    assert.equal(dup.status, 409);
    assert.equal(dup.json.duplicate, true);

    // Failure with DEV_LEAD_INBOX_FALLBACK=0 returns 502 and releases dedup lock
    writeFileSync(mockFailFlagFile, '1');
    const failed = await reqJson(baseUrl, '/api/decide', {
      method: 'POST',
      headers: auth,
      body: { leadName: 'frontend', decisionId: 'P2', title: '是否升级图标库版本？', selectedOption: '升级' },
    });
    assert.equal(failed.status, 502);
    rmSync(mockFailFlagFile, { force: true });

    const retried = await reqJson(baseUrl, '/api/decide', {
      method: 'POST',
      headers: auth,
      body: { leadName: 'frontend', decisionId: 'P2', title: '是否升级图标库版本？', selectedOption: '升级' },
    });
    assert.equal(retried.status, 200);
    assert.equal(retried.json.projectId, 'proj-frontend-111');

    // 3. Pending-ack persisted in SQLite & releasable via /api/pending-ack/clear
    const inFlightSnap = await reqJson(baseUrl, '/api/decisions?scope=all', { headers: auth });
    assert.ok(inFlightSnap.json.inFlightItems.some((d) => d.key === 'frontend::P2'));
    assert.ok(inFlightSnap.json.inFlightItems.some((d) => d.key === 'backend::P1'));

    const cleared = await reqJson(baseUrl, '/api/pending-ack/clear', {
      method: 'POST',
      headers: auth,
      body: { key: 'frontend::P2' },
    });
    assert.equal(cleared.status, 200);
    assert.equal(cleared.json.clearedCount, 1);

    const afterClear = await reqJson(baseUrl, '/api/decisions?scope=all', { headers: auth });
    assert.ok(afterClear.json.decisions.some((d) => d.key === 'frontend::P2'));
    assert.ok(!afterClear.json.inFlightItems.some((d) => d.key === 'frontend::P2'));

    // 4. Resolving via core/cli.py removes item cleanly from inFlight & updates overview recentEvents
    runKernelCli(devLeadHome, ['decision', 'resolve', '--lead=backend', '--decision-id=P1', '--option=调大到 50']);
    const afterResolve = await reqJson(baseUrl, '/api/decisions?scope=all', { headers: auth });
    assert.ok(!afterResolve.json.inFlightItems.some((d) => d.key === 'backend::P1'));

    const feOv = await reqJson(baseUrl, '/api/overview?lead=frontend', { headers: auth });
    const types = feOv.json.instances[0].recentEvents.map((e) => e.type);
    assert.ok(types.includes('decision_snoozed'));
    assert.ok(types.includes('decision_sent'));
    assert.ok(types.includes('ack_cleared'));
  });

  test('GET /api/events streams connected + real-time state_changed when kernel bumps .rev', async () => {
    const url = new URL(`/api/events?token=${encodeURIComponent(token)}`, baseUrl);
    const events = await new Promise((resolvePromise, reject) => {
      const received = [];
      let buf = '';
      let triggered = false;
      const req = httpRequest(
        { hostname: url.hostname, port: url.port, path: `${url.pathname}${url.search}`, method: 'GET' },
        (res) => {
          assert.equal(res.statusCode, 200);
          assert.ok(String(res.headers['content-type']).includes('text/event-stream'));
          const timer = setTimeout(() => { req.destroy(); reject(new Error(`Timed out; got: ${JSON.stringify(received)}`)); }, 4000);

          res.on('data', (chunk) => {
            buf += chunk.toString('utf-8');
            const frames = buf.split('\n\n');
            buf = frames.pop() || '';
            for (const frame of frames) {
              const evMatch = /^event:\s*(.+)$/m.exec(frame);
              if (evMatch) received.push(evMatch[1].trim());
            }
            if (received.includes('connected') && !triggered) {
              triggered = true;
              runKernelCli(devLeadHome, ['events', 'append', '--lead=frontend', '--type=test_rev_bump', '--payload-json={}']);
            }
            if (received.includes('state_changed')) {
              clearTimeout(timer);
              req.destroy();
              resolvePromise(received);
            }
          });
        },
      );
      req.on('error', (err) => { if (!received.includes('state_changed')) reject(err); });
      req.end();
    });
    assert.ok(events.includes('connected'));
    assert.ok(events.includes('state_changed'));
  });

  test('GET /api/file enforces reports/ + SQLite evidence whitelist, blocks traversal/symlinks, serves Range 206 & SVG sandbox', async () => {
    const auth = { 'X-Sidecar-Token': token };

    const rep = await reqJson(baseUrl, '/api/file?lead=frontend&path=reports/T3-1.md', { headers: auth });
    assert.equal(rep.status, 200);
    assert.ok(rep.text.includes('根因已定位'));

    // External video cited in SQLite decision evidences -> Range 206 & 416
    const vidUrl = `/api/file?lead=frontend&path=${encodeURIComponent(linkedVideoFile)}&token=${encodeURIComponent(token)}`;
    const r206 = await reqJson(baseUrl, vidUrl, { headers: { Range: 'bytes=100-249' } });
    assert.equal(r206.status, 206);
    assert.equal(r206.headers['content-range'], `bytes 100-249/${videoBytes.length}`);
    assert.deepEqual(r206.buffer, videoBytes.subarray(100, 250));
    assert.equal((await reqJson(baseUrl, vidUrl, { headers: { Range: 'bytes=99999-100000' } })).status, 416);

    // Blocked security boundaries
    assert.equal((await reqJson(baseUrl, '/api/file?lead=frontend&path=../../../../etc/passwd', { headers: auth })).status, 403);
    assert.equal((await reqJson(baseUrl, `/api/file?lead=frontend&path=${encodeURIComponent(unlinkedSecretFile)}`, { headers: auth })).status, 403);
    assert.equal((await reqJson(baseUrl, '/api/file?lead=frontend&path=reports/evil-link.txt', { headers: auth })).status, 403);
    assert.equal((await reqJson(baseUrl, '/api/file?lead=frontend&path=reports/does-not-exist.md', { headers: auth })).status, 404);

    // SVG inside reports/ gets sandbox CSP + nosniff
    writeFileSync(join(devLeadHome, 'frontend', 'reports', 'diagram.svg'), '<svg xmlns="http://www.w3.org/2000/svg"></svg>', 'utf-8');
    const svg = await reqJson(baseUrl, '/api/file?lead=frontend&path=reports/diagram.svg', { headers: auth });
    assert.equal(svg.status, 200);
    assert.equal(svg.headers['x-content-type-options'], 'nosniff');
    assert.ok(String(svg.headers['content-security-policy']).includes('sandbox'));
  });
});

describe('server.mjs — /api/update/status, /api/update/apply & SSE update_available via update.sh bridge', () => {
  test('detects release, broadcasts SSE update_available, blocks dirty tree (409), applies cleanly without suicide in standalone mode', async () => {
    const root = mkdtempSync(join(tmpdir(), 'dev-lead-panel-update-e2e-'));
    const bareOrigin = join(root, 'origin.git');
    const upstreamDir = join(root, 'upstream');
    const localRepo = join(root, 'local');
    const fakeHome = join(root, 'home');
    const devLeadHome = join(fakeHome, '.local', 'share', 'dev-lead');
    mkdirSync(bareOrigin, { recursive: true });
    mkdirSync(upstreamDir, { recursive: true });
    mkdirSync(fakeHome, { recursive: true });

    const runGit = (cwd, args) => execFileSync('git', ['-C', cwd, ...args], { encoding: 'utf-8', env: { ...process.env, GIT_TERMINAL_PROMPT: '0' } }).trim();
    const runCommit = (cwd, msg) =>
      execFileSync('git', ['-C', cwd, '-c', 'user.name=Test', '-c', 'user.email=t@local', 'commit', '-m', msg], { encoding: 'utf-8', env: { ...process.env, GIT_TERMINAL_PROMPT: '0' } }).trim();

    let started = null;
    try {
      runGit(bareOrigin, ['init', '--bare', '--initial-branch=main']);
      runGit(upstreamDir, ['init', '-b', 'main']);
      mkdirSync(join(upstreamDir, 'skills', 'dev-lead'), { recursive: true });
      mkdirSync(join(upstreamDir, 'hooks'), { recursive: true });
      mkdirSync(join(upstreamDir, 'plugins', 'dev-lead-panel', 'sidecars', 'panel'), { recursive: true });
      copyFileSync(join(REPO_ROOT, 'install.sh'), join(upstreamDir, 'install.sh'));
      chmodSync(join(upstreamDir, 'install.sh'), 0o755);
      copyFileSync(join(REPO_ROOT, 'update.sh'), join(upstreamDir, 'update.sh'));
      chmodSync(join(upstreamDir, 'update.sh'), 0o755);
      writeFileSync(join(upstreamDir, 'skills', 'dev-lead', 'SKILL.md'), '# dev-lead\n', 'utf-8');
      writeFileSync(join(upstreamDir, 'hooks', 'dev-lead-hook.py'), '#!/usr/bin/env python3\nprint("{}")\n', 'utf-8');
      chmodSync(join(upstreamDir, 'hooks', 'dev-lead-hook.py'), 0o755);
      writeFileSync(join(upstreamDir, 'plugins', 'dev-lead-panel', 'plugin.json'), JSON.stringify({ name: 'dev-lead-panel', version: '0.3.0' }) + '\n');
      writeFileSync(join(upstreamDir, 'plugins', 'dev-lead-panel', 'sidecars', 'panel', 'server.mjs'), '#!/usr/bin/env node\n');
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

      writeFileSync(join(upstreamDir, 'plugins', 'dev-lead-panel', 'plugin.json'), JSON.stringify({ name: 'dev-lead-panel', version: '0.4.0' }) + '\n');
      runGit(upstreamDir, ['add', '.']);
      runCommit(upstreamDir, 'release: v0.4.0');
      runGit(upstreamDir, ['push', '--quiet', 'origin', 'main']);
      const commitV4 = runGit(upstreamDir, ['rev-parse', 'HEAD']);

      const apiToken = 'update-e2e-token';
      let restartCalled = false;
      started = startServer({
        devLeadHome,
        uiToken: apiToken,
        port: 0,
        supervised: false,
        registerSignals: false,
        exitOnShutdown: false,
        autoUpdateInitialDelayMs: 600_000,
        autoUpdateRestartDelayMs: 40,
        onBeforeRestart() { restartCalled = true; },
      });
      await new Promise((r) => (started.server.listening ? r() : started.server.once('listening', r)));
      const urlBase = `http://127.0.0.1:${started.server.address().port}`;
      const auth = { 'X-Sidecar-Token': apiToken };

      const st = await reqJson(urlBase, '/api/update/status?force=1', { headers: auth });
      assert.equal(st.status, 200);
      assert.equal(st.json.status, 'update_available');
      assert.equal(st.json.remoteVersion, '0.4.0');
      assert.equal(st.json.remoteCommit, commitV4);

      // Dirty working tree blocked with 409 Chinese error
      const dirtyFile = join(localRepo, 'DIRTY_WIP.txt');
      writeFileSync(dirtyFile, 'wip\n', 'utf-8');
      const dirty = await reqJson(urlBase, '/api/update/apply', { method: 'POST', headers: auth, body: {} });
      assert.equal(dirty.status, 409);
      assert.equal(dirty.json.status, 'skipped_dirty');
      assert.ok(String(dirty.json.error).includes('未提交改动'));
      rmSync(dirtyFile, { force: true });

      // Apply in standalone (unsupervised) mode succeeds WITHOUT calling onBeforeRestart / suicide!
      const applied = await reqJson(urlBase, '/api/update/apply', { method: 'POST', headers: auth, body: {} });
      assert.equal(applied.status, 200);
      assert.equal(applied.json.ok, true);
      assert.equal(applied.json.status, 'updated');
      assert.equal(applied.json.toCommit, commitV4);
      assert.equal(applied.json.restarting, false);
      assert.equal(applied.json.manualRestartRequired, true);
      await new Promise((r) => setTimeout(r, 100));
      assert.equal(restartCalled, false, 'Standalone mode MUST NEVER trigger self-exit / restart callback');
    } finally {
      started?.shutdown();
      rmSync(root, { recursive: true, force: true });
    }
  });
});
