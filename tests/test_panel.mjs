/**
 * Comprehensive zero-dependency Node test suite for dev-lead-panel
 * (parser.mjs + server.mjs: decisions, snooze, SSE, decide dedup & projectId, file whitelist & Range 206).
 */

import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import {
  chmodSync,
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
import { computeSnoozeUntilMs, formatDecisionMessage } from '../plugins/dev-lead-panel/sidecars/panel/server.mjs';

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

    // Instance 1: frontend (older item P1 + newer item P2)
    const instA = join(devLeadHome, 'frontend');
    mkdirSync(join(instA, 'reports'), { recursive: true });
    writeFileSync(join(instA, '.owner'), 'conv-frontend-001\n', 'utf-8');
    writeFileSync(join(instA, 'reports', 'T3-1.md'), '# 详细报告\n\n- 根因已定位\n', 'utf-8');
    symlinkSync(unlinkedSecretFile, join(instA, 'reports', 'evil-link.txt'));
    writeFileSync(
      join(instA, 'state.md'),
      [
        '# frontend',
        '',
        '## 待拍板',
        `- **P1 · 修复大文件转存超限提示？** \`since:2026-12-24 10:00\` \`#1042\``,
        '  - 背景：转存入口漏校验会报错。',
        `  - 证据：[录屏 0:18](${linkedVideoFile}) | [详报](reports/T3-1.md) | [#1042](https://example.com/issues/1042)`,
        '  - 选项：★ 修复并重发 PR | 暂不修改',
        '- **P2 · 是否升级图标库版本？** `since:2026-12-24 12:00`',
        '  - 选项：升级 | 暂缓',
      ].join('\n'),
      'utf-8',
    );

    // Instance 2: backend (middle timestamp)
    const instB = join(devLeadHome, 'backend');
    mkdirSync(join(instB, 'reports'), { recursive: true });
    writeFileSync(join(instB, '.owner'), 'conv-backend-002\n', 'utf-8');
    writeFileSync(
      join(instB, 'state.md'),
      [
        '# backend',
        '',
        '## 待拍板',
        '- **P1 · 数据库连接池上限调整？** `since:2026-12-24 11:00`',
        '  - 背景：高峰期偶发排队。',
        '  - 选项：★ 调大到 50 | 维持现状',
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
      ['GET', '/api/events', null],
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
  });
});
