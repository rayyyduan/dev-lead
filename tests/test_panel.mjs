/**
 * End-to-end Node test suite for the ultra-thin SQLite-backed dev-lead-panel gateway:
 *   - kernel-client.mjs (pure read-only GETs never mutate disk, SQLite WAL RPC)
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

import {
  createKernelClient,
  ERROR_CODE_TO_HTTP_STATUS,
  inferStatusCode,
} from '../plugins/dev-lead-panel/sidecars/panel/lib/infra/kernel-client.mjs';
import { createRevWatcher } from '../plugins/dev-lead-panel/sidecars/panel/lib/infra/rev-watcher.mjs';
import { computeSnoozeUntilMs, formatDecisionMessage, startServer } from '../plugins/dev-lead-panel/sidecars/panel/server.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = resolve(__dirname, '..');
const SERVER_PATH = join(REPO_ROOT, 'plugins', 'dev-lead-panel', 'sidecars', 'panel', 'server.mjs');
const CORE_CLI = join(REPO_ROOT, 'runtime', 'cli.py');
const PY_BIN = process.env.DEV_LEAD_PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
process.env.DEV_LEAD_DISABLE_ASYNC_PUMP = '1';
const PY_ENV = { ...process.env, PYTHONUTF8: '1', PYTHONIOENCODING: 'utf-8', DEV_LEAD_DISABLE_ASYNC_PUMP: '1' };

function makeNodeExecutable(dir, baseName, code) {
  const scriptPath = join(dir, `${baseName}.mjs`);
  writeFileSync(scriptPath, `#!/usr/bin/env node\n${code}`, 'utf-8');
  chmodSync(scriptPath, 0o755);
  if (process.platform === 'win32') {
    const cmdPath = join(dir, `${baseName}.cmd`);
    writeFileSync(cmdPath, `@echo off\r\n"${process.execPath}" "${scriptPath}" %*\r\n`, 'utf-8');
    return cmdPath;
  }
  return scriptPath;
}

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
    execFileSync(PY_BIN, [CORE_CLI, `--home=${devLeadHome}`, ...args], { encoding: 'utf-8', env: PY_ENV }),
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

      // local.md edit triggers reason='local'
      writeFileSync(join(tmp, 'local.md'), '- 自动更新：off\n', 'utf-8');
      await new Promise((r) => setTimeout(r, 180));
      assert.ok(events.some((e) => e.reason === 'local'), `expected local event, got ${JSON.stringify(events)}`);
    } finally {
      watcher.close();
      rmSync(tmp, { recursive: true, force: true });
    }
  });
});

describe('server.mjs — full HTTP, SQLite WAL snapshots, SSE .rev, Snooze, Decide & File Whitelist integration', () => {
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
  let hasEvilLink = false;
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

    // Seed instances, owners, tasks, and pending decisions directly via core/cli.py (SQLite WAL).
    const instA = join(devLeadHome, 'frontend');
    mkdirSync(join(instA, 'reports'), { recursive: true });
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
    hasEvilLink = false;
    try {
      symlinkSync(unlinkedSecretFile, join(instA, 'reports', 'evil-link.txt'));
      hasEvilLink = true;
    } catch {
      if (process.platform !== 'win32') throw new Error('Failed to create symlink on POSIX');
    }

    runKernelCli(devLeadHome, [
      'instance', 'upsert', '--name=frontend', '--role=meta',
      '--scope=前端工作台与总控调度', '--header=> 🐱：前端测试猫语',
      '--workspace=/workspace/frontend（分支 `feat/panel`）',
      '--monitor=PR #1042 CI 构建状态',
    ]);
    runKernelCli(devLeadHome, ['instance', 'claim-owner', '--name=frontend', '--session-id=conv-frontend-001', '--harness=antigravity']);
    runKernelCli(devLeadHome, [
      'decision', 'create', '--lead=frontend', '--decision-id=P1',
      '--title=修复大文件转存超限提示？', '--body=转存入口漏校验会报错。',
      '--issue-id=#1042', '--issue-url=https://example.com/issues/1042',
      `--since-ms=${Date.parse('2026-12-24T10:00:00Z')}`,
      `--options-json=${JSON.stringify([{ label: '修复并重发 PR', recommended: true }, { label: '暂不修改', recommended: false }])}`,
      `--evidences-json=${JSON.stringify([
        { type: 'video', label: '录屏 0:18', path: linkedVideoFile },
        { type: 'report', label: '详报', path: 'reports/T3-1.md' },
        { type: 'link', label: '#1042', url: 'https://example.com/issues/1042' },
      ])}`,
    ]);
    runKernelCli(devLeadHome, [
      'decision', 'create', '--lead=frontend', '--decision-id=P2',
      '--title=是否升级图标库版本？', '--body=升级图标库需要核对现有页面尺寸与对齐。',
      `--since-ms=${Date.parse('2026-12-24T12:00:00Z')}`,
      `--options-json=${JSON.stringify([{ label: '升级', recommended: false }, { label: '暂缓', recommended: false }])}`,
    ]);
    runKernelCli(devLeadHome, [
      'task', 'create', '--lead=frontend', '--code=T3-1', '--title=修复大文件校验提示',
      '--agent-id=fe-agent-1', '--summary-path=reports/T3-1.summary.md',
    ]);
    runKernelCli(devLeadHome, [
      'task', 'create', '--lead=frontend', '--code=T3-2', '--title=补充图标回归单测',
      '--agent-id=fe-agent-2', '--model-tier=flash',
    ]);

    const instB = join(devLeadHome, 'backend');
    mkdirSync(join(instB, 'reports'), { recursive: true });
    runKernelCli(devLeadHome, ['instance', 'upsert', '--name=backend', '--workspace=/workspace/backend']);
    runKernelCli(devLeadHome, ['instance', 'claim-owner', '--name=backend', '--session-id=conv-backend-002', '--harness=antigravity']);
    runKernelCli(devLeadHome, [
      'decision', 'create', '--lead=backend', '--decision-id=P1',
      '--title=数据库连接池上限调整？', '--body=高峰期偶发排队。',
      `--since-ms=${Date.parse('2026-12-24T11:00:00Z')}`,
      `--options-json=${JSON.stringify([{ label: '调大到 50', recommended: true }, { label: '维持现状', recommended: false }])}`,
    ]);
    runKernelCli(devLeadHome, [
      'task', 'create', '--lead=backend', '--code=T9', '--title=连接池压测评估',
      '--agent-id=be-agent-1', '--model-tier=flash',
    ]);

    // Mock ANTIGRAVITY_AGENTAPI_EXE
    mockLogFile = join(tmpDir, 'mock-agentapi.jsonl');
    mockFailFlagFile = join(tmpDir, 'mock-should-fail');
    const mockExe = makeNodeExecutable(
      tmpDir,
      'mock-ls',
      `import { appendFileSync, existsSync } from 'node:fs';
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
    );

    proc = spawn(process.execPath, [SERVER_PATH], {
      env: {
        ...PY_ENV,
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
    if (process.platform !== 'win32') {
      assert.equal(existsSync(join(devLeadHome, '.panel-url')), false, '.panel-url should be cleaned up on shutdown');
    }
    rmSync(tmpDir, { recursive: true, force: true });
  });

  test('serves SQLite WAL database and all modular static CSS/JS assets', async () => {
    assert.equal(existsSync(join(devLeadHome, 'dev-lead.db')), true, 'dev-lead.db should exist');
    if (process.platform !== 'win32') {
      assert.equal(statSync(join(devLeadHome, '.panel-url')).mode & 0o777, 0o600);
    }

    const health = await reqJson(baseUrl, '/health');
    assert.equal(health.status, 200);
    assert.equal(health.json.ok, true);
    assert.equal(health.json.tokenRequired, true);

    const expectedAssets = [
      ['/', 'text/html'],
      ['/boot-guard.js', 'application/javascript'],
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
      ['/client/boot-recovery.js', 'application/javascript'],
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

    // Boot guard & classic bundle static assets + zero inline/module scripts in served HTML
    const guardRes = await reqJson(baseUrl, '/boot-guard.js');
    assert.equal(guardRes.status, 200);
    assert.ok(guardRes.text.includes('__DEV_LEAD_PANEL_BOOTED__'));
    assert.ok(guardRes.text.includes('__DEV_LEAD_PANEL_MARK_BOOTED__'));
    assert.ok(guardRes.text.includes('5000'));

    const bundleRes = await reqJson(baseUrl, '/app.bundle.js');
    assert.equal(bundleRes.status, 200);
    assert.ok(String(bundleRes.headers['content-type']).includes('application/javascript'));
    assert.equal(bundleRes.headers['cache-control'], 'no-store');
    assert.equal(bundleRes.headers['x-content-type-options'], 'nosniff');

    const rootHtmlRes = await reqJson(baseUrl, '/');
    assert.equal(rootHtmlRes.status, 200);
    assert.ok(rootHtmlRes.text.includes('<script src="/boot-guard.js"></script>'));
    assert.ok(rootHtmlRes.text.includes('<script id="panel-app-script" src="/app.bundle.js"></script>'));
    assert.ok(!/type\s*=\s*["']module["']/i.test(rootHtmlRes.text), 'index.html must not use type="module"');
    const inlineScripts = [...rootHtmlRes.text.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi)].filter(
      ([, attrs, body]) => !/\bsrc=/.test(attrs) || body.trim().length > 0,
    );
    assert.equal(inlineScripts.length, 0, 'index.html must not contain inline scripts');
  });

  test('GET /app.bundle.js + /boot-guard.js boot end-to-end inside a classic vm sandbox and render first decision', async () => {
    const vm = await import('node:vm');
    const [guardRes, bundleRes, decisionsRes] = await Promise.all([
      reqJson(baseUrl, '/boot-guard.js'),
      reqJson(baseUrl, '/app.bundle.js'),
      reqJson(baseUrl, '/api/decisions?scope=all', { headers: { 'X-Sidecar-Token': token } }),
    ]);
    assert.equal(guardRes.status, 200);
    assert.equal(bundleRes.status, 200);
    assert.equal(decisionsRes.status, 200);
    assert.doesNotThrow(() => new vm.Script(bundleRes.text, { filename: 'app.bundle.js' }));

    const elements = new Map();
    const makeNode = (tag = 'div', id = '', classes = []) => {
      const cls = new Set(classes);
      const attrs = new Map();
      const node = {
        tagName: tag.toUpperCase(),
        id,
        textContent: '',
        innerHTML: '',
        value: '',
        title: '',
        placeholder: '',
        disabled: false,
        clientHeight: 20,
        scrollHeight: 20,
        scrollTop: 0,
        children: [],
        dataset: {},
        style: { getPropertyValue: () => '', setProperty: () => {}, removeProperty: () => {} },
        classList: {
          add: (...xs) => xs.forEach((x) => cls.add(x)),
          remove: (...xs) => xs.forEach((x) => cls.delete(x)),
          contains: (x) => cls.has(x),
          toggle: (x, f) => (f === undefined ? (cls.has(x) ? cls.delete(x) : cls.add(x)) : f ? cls.add(x) : cls.delete(x)),
        },
        set className(v) { cls.clear(); String(v || '').split(/\s+/).filter(Boolean).forEach((x) => cls.add(x)); },
        get className() { return [...cls].join(' '); },
        setAttribute: (k, v) => attrs.set(k, String(v)),
        getAttribute: (k) => attrs.get(k) ?? null,
        addEventListener: () => {},
        removeEventListener: () => {},
        appendChild: (child) => { node.children.push(child); return child; },
        querySelector: () => null,
        querySelectorAll: () => [],
        closest: () => null,
        focus: () => {},
        blur: () => {},
      };
      if (id) elements.set(id, node);
      return node;
    };

    const htmlRes = await reqJson(baseUrl, '/');
    for (const m of htmlRes.text.matchAll(/<([a-z0-9-]+)\b[^>]*\bid="([^"]+)"([^>]*)>/gi)) {
      const fullTag = m[0];
      const clsMatch = /\bclass="([^"]*)"/.exec(fullTag);
      makeNode(m[1], m[2], clsMatch ? clsMatch[1].split(/\s+/).filter(Boolean) : []);
    }
    elements.get('panel-app-script')?.setAttribute('src', '/app.bundle.js');

    const fetchedUrls = [];
    const intervals = [];
    const timeouts = [];
    const uncaught = [];
    const winListeners = new Map();
    const doc = {
      readyState: 'complete',
      hidden: false,
      title: '',
      documentElement: makeNode('html'),
      body: makeNode('body'),
      getElementById: (id) => elements.get(id) || null,
      createElement: (tag) => makeNode(tag),
      querySelector: () => null,
      querySelectorAll: () => [],
      addEventListener: () => {},
      removeEventListener: () => {},
    };
    const win = {
      document: doc,
      parent: {},
      innerWidth: 1200,
      location: { href: 'plugin://dev-lead-panel/index.html', protocol: 'plugin:', search: '', pathname: '/index.html', hash: '', reload: () => {} },
      history: { replaceState: () => {} },
      matchMedia: () => ({ matches: true, addEventListener: () => {}, removeEventListener: () => {} }),
      getComputedStyle: () => ({ backgroundColor: 'rgb(17, 18, 20)', getPropertyValue: () => '' }),
      MutationObserver: class { observe() {} disconnect() {} },
      addEventListener: (ev, fn) => {
        if (!winListeners.has(ev)) winListeners.set(ev, new Set());
        winListeners.get(ev).add(fn);
      },
      removeEventListener: (ev, fn) => winListeners.get(ev)?.delete(fn),
      requestAnimationFrame: (fn) => { fn(); return 1; },
      cancelAnimationFrame: () => {},
      sidecar: {
        conversationId: '',
        ui: { setTabTitle: () => {} },
        fetch: async (url) => {
          fetchedUrls.push(String(url));
          if (String(url).startsWith('/api/decisions')) {
            return { ok: true, status: 200, json: async () => decisionsRes.json };
          }
          if (String(url).startsWith('/api/update/status')) {
            return { ok: true, status: 200, json: async () => ({ ok: true, status: 'up_to_date', available: false }) };
          }
          return { ok: true, status: 200, json: async () => ({ ok: true }) };
        },
      },
    };
    const ctx = vm.createContext({
      window: win,
      self: win,
      globalThis: win,
      document: doc,
      URL,
      URLSearchParams,
      Headers,
      AbortController,
      console: {
        ...console,
        error: (...args) => uncaught.push(args.map(String).join(' ')),
      },
      requestAnimationFrame: win.requestAnimationFrame,
      cancelAnimationFrame: win.cancelAnimationFrame,
      getComputedStyle: win.getComputedStyle,
      MutationObserver: win.MutationObserver,
      setTimeout: (fn, ms) => { const id = setTimeout(fn, ms); timeouts.push(id); return id; },
      clearTimeout: (id) => clearTimeout(id),
      setInterval: (fn, ms) => { const id = setInterval(fn, ms); intervals.push(id); return id; },
      clearInterval: (id) => clearInterval(id),
      fetch: win.sidecar.fetch,
    });
    win.window = win;
    const onNodeRejection = (reason) => {
      for (const fn of winListeners.get('unhandledrejection') || []) fn({ reason });
    };
    win.addEventListener('error', (ev) => uncaught.push(String(ev?.error || ev?.message || ev)));
    win.addEventListener('unhandledrejection', (ev) => uncaught.push(String(ev?.reason || ev)));
    process.on('unhandledRejection', onNodeRejection);

    try {
      vm.runInContext(guardRes.text, ctx, { filename: 'boot-guard.js' });
      assert.equal(win.__DEV_LEAD_PANEL_BOOTED__, false);
      vm.runInContext(bundleRes.text, ctx, { filename: 'app.bundle.js' });
      await new Promise((r) => setTimeout(r, 40));

      assert.deepEqual(uncaught, []);
      assert.ok(fetchedUrls.some((u) => u.startsWith('/api/decisions')), `expected /api/decisions fetch, got ${JSON.stringify(fetchedUrls)}`);
      assert.equal(win.__DEV_LEAD_PANEL_BOOTED__, true, 'panel must mark booted after first frame');
      assert.equal(elements.get('boot-state').classList.contains('hidden'), true, '#boot-state must be hidden after boot');
      assert.equal(elements.get('boot-state').classList.contains('is-error'), false, '#boot-state must not be in error state');
      assert.equal(elements.get('triage-view').classList.contains('hidden'), false, '#triage-view must be visible');
      assert.equal(elements.get('decision-title').textContent, '修复大文件转存超限提示？');
      assert.ok(elements.get('option-row').children.length >= 2, '#option-row should render decision options');
    } finally {
      process.off('unhandledRejection', onNodeRejection);
      for (const id of intervals) clearInterval(id);
      for (const id of timeouts) clearTimeout(id);
    }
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

  test('GET /api/decisions, /api/overview, and /api/state serve SQLite snapshots', async () => {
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

    // 2. POST /api/decision defaults to resolve=true (atomic resolve + 5s server undo) + requestId idempotency
    const dec1 = await reqJson(baseUrl, '/api/decision', {
      method: 'POST',
      headers: auth,
      body: {
        leadName: 'backend', decisionId: 'P1', title: '数据库连接池上限调整？',
        selectedOption: '调大到 50', note: '先压测验证', requestId: 'req-backend-p1-a',
      },
    });
    assert.equal(dec1.status, 200);
    assert.equal(dec1.json.projectId, 'proj-backend-222');
    assert.equal(dec1.json.message, '[拍板 P1 · 数据库连接池上限调整？] 调大到 50；补充：先压测验证');
    assert.ok(dec1.json.deliveryId);
    assert.equal(dec1.json.version, 2);
    assert.equal(dec1.json.status, 'resolved');
    assert.equal(existsSync(join(devLeadHome, '.pending-ack.json')), false, 'Must persist in SQLite, not .pending-ack.json');

    // Same requestId retry is idempotent (HTTP 200, idempotent=true)
    const idemp = await reqJson(baseUrl, '/api/decide', {
      method: 'POST',
      headers: auth,
      body: {
        leadName: 'backend', decisionId: 'P1', selectedOption: '调大到 50', requestId: 'req-backend-p1-a',
      },
    });
    assert.equal(idemp.status, 200);
    assert.equal(idemp.json.idempotent, true);
    assert.equal(idemp.json.deliveryId, dec1.json.deliveryId);

    // Submitting a different requestId on already-resolved P1 returns HTTP 409 DECISION_CONFLICT
    const staleResolved = await reqJson(baseUrl, '/api/decide', {
      method: 'POST',
      headers: auth,
      body: {
        leadName: 'backend', decisionId: 'P1', selectedOption: '旧版本提交',
        requestId: 'req-backend-p1-stale', expectedVersion: 1,
      },
    });
    assert.equal(staleResolved.status, 409);
    assert.equal(staleResolved.json.errorCode, 'DECISION_CONFLICT');

    // Server-side 5s undo window via POST /api/decisions/undo rolls back to pending cleanly
    const undone = await reqJson(baseUrl, '/api/decisions/undo', {
      method: 'POST',
      headers: auth,
      body: { deliveryId: dec1.json.deliveryId, reason: 'panel_undo_test' },
    });
    assert.equal(undone.status, 200);
    assert.equal(undone.json.ok, true);
    assert.equal(undone.json.delivery.state, 'undone');
    assert.equal(undone.json.decision.status, 'pending');

    // After undo, re-submitting with new option & current version succeeds atomically
    const reSub = await reqJson(baseUrl, '/api/decision', {
      method: 'POST',
      headers: auth,
      body: {
        leadName: 'backend', decisionId: 'P1', title: '数据库连接池上限调整？',
        selectedOption: '维持现状', note: '先压测验证', requestId: 'req-backend-p1-final',
        expectedVersion: undone.json.decision.version,
      },
    });
    assert.equal(reSub.status, 200);
    assert.equal(reSub.json.status, 'resolved');

    // Failure with DEV_LEAD_INBOX_FALLBACK=0 returns 502 and allows clean retry (test explicit resolve:false for pending-ack/clear)
    writeFileSync(mockFailFlagFile, '1');
    const failed = await reqJson(baseUrl, '/api/decide', {
      method: 'POST',
      headers: auth,
      body: { leadName: 'frontend', decisionId: 'P2', title: '是否升级图标库版本？', selectedOption: '升级', resolve: false },
    });
    assert.equal(failed.status, 502);
    rmSync(mockFailFlagFile, { force: true });

    const retried = await reqJson(baseUrl, '/api/decide', {
      method: 'POST',
      headers: auth,
      body: { leadName: 'frontend', decisionId: 'P2', title: '是否升级图标库版本？', selectedOption: '升级', resolve: false },
    });
    assert.equal(retried.status, 200);
    assert.equal(retried.json.projectId, 'proj-frontend-111');
    assert.equal(retried.json.status, 'pending');

    // 3. Pending-ack persisted in SQLite (when resolve=false) & releasable via /api/pending-ack/clear
    const inFlightSnap = await reqJson(baseUrl, '/api/decisions?scope=all', { headers: auth });
    assert.ok(inFlightSnap.json.inFlightItems.some((d) => d.key === 'frontend::P2'));
    assert.ok(!inFlightSnap.json.decisions.some((d) => d.key === 'backend::P1'), 'atomically resolved P1 disappears from pending list');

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

    // 4. Resolving via core/cli.py on already-resolved backend::P1 is idempotent (no error)
    const idempResolve = runKernelCli(devLeadHome, ['decision', 'resolve', '--lead=backend', '--decision-id=P1', '--option=维持现状']);
    assert.equal(idempResolve.ok, true);
    assert.equal(idempResolve.alreadyResolved, true);
    const afterResolve = await reqJson(baseUrl, '/api/decisions?scope=all', { headers: auth });
    assert.ok(!afterResolve.json.inFlightItems.some((d) => d.key === 'backend::P1'));

    const feOv = await reqJson(baseUrl, '/api/overview?lead=frontend', { headers: auth });
    const types = feOv.json.instances[0].recentEvents.map((e) => e.type);
    assert.ok(types.includes('decision_snoozed'));
    assert.ok(types.includes('decision_sent'));
    assert.ok(types.includes('ack_cleared'));
  });

  test('GET /api/events streams connected (with server pid) + real-time state_changed when kernel bumps .rev', async () => {
    const health = await reqJson(baseUrl, '/health');
    const url = new URL(`/api/events?token=${encodeURIComponent(token)}`, baseUrl);
    const { received, connectedPayload } = await new Promise((resolvePromise, reject) => {
      const receivedEvents = [];
      let connectedData = null;
      let buf = '';
      let triggered = false;
      const req = httpRequest(
        { hostname: url.hostname, port: url.port, path: `${url.pathname}${url.search}`, method: 'GET' },
        (res) => {
          assert.equal(res.statusCode, 200);
          assert.ok(String(res.headers['content-type']).includes('text/event-stream'));
          const timer = setTimeout(() => { req.destroy(); reject(new Error(`Timed out; got: ${JSON.stringify(receivedEvents)}`)); }, 4000);

          res.on('data', (chunk) => {
            buf += chunk.toString('utf-8');
            const frames = buf.split('\n\n');
            buf = frames.pop() || '';
            for (const frame of frames) {
              const evMatch = /^event:\s*(.+)$/m.exec(frame);
              const dataMatch = /^data:\s*(.+)$/m.exec(frame);
              if (evMatch) {
                const name = evMatch[1].trim();
                receivedEvents.push(name);
                if (name === 'connected' && dataMatch) {
                  try { connectedData = JSON.parse(dataMatch[1].trim()); } catch { connectedData = null; }
                }
              }
            }
            if (receivedEvents.includes('connected') && !triggered) {
              triggered = true;
              runKernelCli(devLeadHome, ['events', 'append', '--lead=frontend', '--type=test_rev_bump', '--payload-json={}']);
            }
            if (receivedEvents.includes('state_changed')) {
              clearTimeout(timer);
              req.destroy();
              resolvePromise({ received: receivedEvents, connectedPayload: connectedData });
            }
          });
        },
      );
      req.on('error', (err) => { if (!receivedEvents.includes('state_changed')) reject(err); });
      req.end();
    });
    assert.ok(received.includes('connected'));
    assert.ok(received.includes('state_changed'));
    assert.equal(connectedPayload?.ok, true);
    assert.equal(connectedPayload?.pid, health.json.pid);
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
    if (hasEvilLink) {
      assert.equal((await reqJson(baseUrl, '/api/file?lead=frontend&path=reports/evil-link.txt', { headers: auth })).status, 403);
    }
    assert.equal((await reqJson(baseUrl, '/api/file?lead=frontend&path=reports/does-not-exist.md', { headers: auth })).status, 404);

    // SVG inside reports/ gets sandbox CSP + nosniff
    writeFileSync(join(devLeadHome, 'frontend', 'reports', 'diagram.svg'), '<svg xmlns="http://www.w3.org/2000/svg"></svg>', 'utf-8');
    const svg = await reqJson(baseUrl, '/api/file?lead=frontend&path=reports/diagram.svg', { headers: auth });
    assert.equal(svg.status, 200);
    assert.equal(svg.headers['x-content-type-options'], 'nosniff');
    assert.ok(String(svg.headers['content-security-policy']).includes('sandbox'));
  });
});

describe(
  'server.mjs — /api/update/status, /api/update/apply & SSE update_available via update.sh bridge',
  { skip: process.platform === 'win32' ? 'Unix bash install.sh/update.sh bridge runs on POSIX' : false },
  () => {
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
      delete installEnv.CLAUDE_CONFIG_DIR;
      delete installEnv.CODEX_HOME;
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

describe('server.mjs — Phase 4 plugin proxy (/api/plugins, /api/plugins/:id/action) & 4-slot pluginSlots E2E', () => {
  test('enforces auth, proxies plugin list & allowlisted actions, rejects undeclared actions (403), and serves 4-slot pluginSlots', async () => {
    const tmpRoot = mkdtempSync(join(tmpdir(), 'dev-lead-panel-plugins-e2e-'));
    const devLeadHome = join(tmpRoot, 'dev-lead');
    const mockRepo = join(tmpRoot, 'sample-repo');
    mkdirSync(devLeadHome, { recursive: true });
    mkdirSync(mockRepo, { recursive: true });
    writeFileSync(join(mockRepo, 'README.md'), '# Clean Repo\n', 'utf-8');

    const apiToken = 'plugin-e2e-token-006';
    let started = null;
    try {
      runKernelCli(devLeadHome, ['plugin', 'sync']);
      runKernelCli(devLeadHome, ['instance', 'upsert', '--name=fe', `--workspace=${mockRepo}`]);
      runKernelCli(devLeadHome, ['instance', 'claim-owner', '--name=fe', '--session-id=conv-fe-01', '--harness=antigravity']);
      runKernelCli(devLeadHome, ['decision', 'create', '--lead=fe', '--decision-id=P1', '--title=是否合并 PR #42？', '--body=CI 已全绿，确认是否现在合并主干。', '--allow-freeform']);

      // Seed all 4 slots + a tripped plugin + a future unknown-kind (`chart_v2`) card directly in SQLite
      const seedPy = `
import sys
sys.path.insert(0, ${JSON.stringify(REPO_ROOT)})
from core.schema import open_db
from runtime.plugins.store_state import put_plugin_ui_state, record_plugin_failure
conn = open_db(${JSON.stringify(devLeadHome)})
try:
    put_plugin_ui_state(
        conn, 'builtin.protected-device-guard', 'topbar_badge', 'guard-pill',
        kind='badge', title='真机保护已启用', fallback_text='真机保护规则正在生效',
        payload={'label': '真机保护 ON'}, severity='ready',
    )
    put_plugin_ui_state(
        conn, 'builtin.github-intake', 'decision_meta_row', 'fe::P1',
        kind='key_value', title='PR #42', fallback_text='PR #42 · CI 通过',
        payload={'decisionKey': 'fe::P1', 'entries': [{'key': 'CI', 'value': '全部通过'}, {'key': '链接', 'value': '#42', 'url': 'https://github.com/rayyyduan/dev-lead/pull/42'}]},
        severity='ready',
    )
    put_plugin_ui_state(
        conn, 'builtin.github-intake', 'overview_card', 'future-chart-v2',
        kind='chart_v2', title='PR 吞吐趋势（未来样式）',
        fallback_text='近 7 日 PR 合并率 94%（测试未知组件降级展示）',
        payload={'series': [91, 94]}, severity='info',
    )
    put_plugin_ui_state(
        conn, 'builtin.repo-health-patrol', 'drawer_tab', 'patrol-notes',
        kind='markdown_card', title='巡检摘要', fallback_text='巡检完成',
        payload={'markdown': '**状态良好** · [查看](https://example.com/report)'}, severity='info',
    )
    # Trip webhook-notifier 3 times to verify synthesized tripped pill in topbarBadges
    for i in range(3):
        record_plugin_failure(conn, 'builtin.webhook-notifier', f'timeout-{i}')
finally:
    conn.close()
`;
      execFileSync(PY_BIN, ['-c', seedPy], { encoding: 'utf-8', env: PY_ENV });

      started = startServer({
        devLeadHome,
        uiToken: apiToken,
        port: 0,
        registerSignals: false,
        exitOnShutdown: false,
        enableAutoUpdate: false,
      });
      await new Promise((r) => (started.server.listening ? r() : started.server.once('listening', r)));
      const urlBase = `http://127.0.0.1:${started.server.address().port}`;
      const auth = { 'X-Sidecar-Token': apiToken };

      // 1. Static assets for plugin slots are served with 200
      const cssRes = await reqJson(urlBase, '/styles/plugin-slots.css');
      assert.equal(cssRes.status, 200);
      assert.ok(cssRes.text.includes('.ps-overview-grid'));
      const jsRes = await reqJson(urlBase, '/client/render-plugin-slots.js');
      assert.equal(jsRes.status, 200);
      assert.ok(jsRes.text.includes('renderPluginCardHtml'));

      // 2. GET /api/plugins requires token (401 without, 200 with)
      const unauthList = await reqJson(urlBase, '/api/plugins');
      assert.equal(unauthList.status, 401);
      const listRes = await reqJson(urlBase, '/api/plugins', { headers: auth });
      assert.equal(listRes.status, 200);
      assert.equal(listRes.json.ok, true);
      assert.ok(listRes.json.plugins.some((p) => p.id === 'builtin.repo-health-patrol'));
      assert.ok(listRes.json.plugins.some((p) => p.id === 'builtin.github-intake'));

      // 3. Snapshots preserve backward-compatible empty 4-slot pluginSlots container after ui_slots removal
      const decRes = await reqJson(urlBase, '/api/decisions?scope=all', { headers: auth });
      assert.equal(decRes.status, 200);
      const slots = decRes.json.pluginSlots;
      assert.deepEqual(slots, {
        topbarBadges: [],
        overviewCards: [],
        decisionMetaByKey: {},
        drawerTabs: [],
      });

      // 4. POST /api/plugins/:id/action enforces auth, input validation, and kernel allowedActions allowlist
      const unauthAct = await reqJson(urlBase, '/api/plugins/builtin.repo-health-patrol/action', {
        method: 'POST', body: { action: 'run_now' },
      });
      assert.equal(unauthAct.status, 401);

      const badId = await reqJson(urlBase, '/api/plugins/bad..id/action', {
        method: 'POST', headers: auth, body: { action: 'run_now' },
      });
      assert.equal(badId.status, 400);

      const deniedAct = await reqJson(urlBase, '/api/plugins/builtin.repo-health-patrol/action', {
        method: 'POST', headers: auth, body: { action: 'unauthorized_wipe' },
      });
      assert.equal(deniedAct.status, 403);
      assert.equal(deniedAct.json.ok, false);
      assert.ok(String(deniedAct.json.error).includes('allowedActions'));

      // 5. Allowlisted action (`run_now`) executes cleanly and persists patrol result into plugin_ui_state
      const okAct = await reqJson(urlBase, '/api/plugins/builtin.repo-health-patrol/action', {
        method: 'POST', headers: auth, body: { action: 'run_now', payload: { repo: mockRepo } },
      });
      assert.equal(okAct.status, 200, okAct.text);
      assert.equal(okAct.json.ok, true);
      assert.equal(okAct.json.action, 'run_now');

      const ovRes = await reqJson(urlBase, '/api/overview?scope=all', { headers: auth });
      assert.equal(ovRes.status, 200);
      assert.deepEqual(ovRes.json.pluginSlots, {
        topbarBadges: [],
        overviewCards: [],
        decisionMetaByKey: {},
        drawerTabs: [],
      });
      const persistedCount = Number(
        execFileSync(
          PY_BIN,
          [
            '-c',
            `import sys; sys.path.insert(0, ${JSON.stringify(REPO_ROOT)}); `
            + `from core.schema import open_db; from runtime.plugins.store_state import query_ui_state_by_slot; `
            + `c = open_db(${JSON.stringify(devLeadHome)}); `
            + `rows = [r for r in query_ui_state_by_slot(c, 'overview_card') if r['card_id'] == 'repo-health-patrol']; `
            + `c.close(); print(len(rows))`,
          ],
          { encoding: 'utf-8', env: PY_ENV },
        ).trim(),
      );
      assert.equal(persistedCount, 1, 'Action should persist fresh repo-health-patrol row into plugin_ui_state');
    } finally {
      started?.shutdown();
      rmSync(tmpRoot, { recursive: true, force: true });
    }
  });

  test('routes 5th harness plugin via POST /api/decide into inbox_queued without washing back to antigravity', async () => {
    const tmpRoot = mkdtempSync(join(tmpdir(), 'dev-lead-panel-5th-decide-'));
    const devLeadHome = join(tmpRoot, 'dev-lead');
    const wsDir = join(devLeadHome, 'plugins', 'harness-windsurf');
    mkdirSync(wsDir, { recursive: true });
    writeFileSync(
      join(wsDir, 'dev-lead-plugin.json'),
      JSON.stringify(
        {
          manifestVersion: 1,
          id: 'local.harness-windsurf',
          name: 'Windsurf Harness',
          version: '1.0.0',
          compatibility: { pluginApiVersion: '>=1.0 <2.0', requiredCapabilities: ['harness.v1'] },
          runtime: { mode: 'declarative' },
          contributes: {
            harnesses: [
              {
                harnessId: 'windsurf',
                aliases: ['codeium'],
                detectPriority: 15,
                badge: { id: 'windsurf', label: 'Windsurf', tone: 'windsurf', show: true },
                transportSpec: {
                  mode: 'inbox_queued',
                  defaultDelivery: 'inbox_queued',
                  requiresConversationId: false,
                },
              },
            ],
          },
        },
        null,
        2,
      ),
      'utf-8',
    );

    const apiToken = 'fifth-client-decide-token';
    let started = null;
    try {
      const cliEnv = { ...PY_ENV, DEV_LEAD_HOME: devLeadHome };
      const cli = (args) =>
        JSON.parse(execFileSync(PY_BIN, [CORE_CLI, `--home=${devLeadHome}`, ...args], { encoding: 'utf-8', env: cliEnv }));

      cli(['plugin', 'sync']);
      cli(['instance', 'upsert', '--name=ws-lead']);
      // Short non-Antigravity session id `ws` (would fail isValidConvId if washed back to antigravity!) + alias `codeium` -> owner harness `windsurf`.
      cli(['instance', 'claim-owner', '--name=ws-lead', '--session-id=ws', '--harness=codeium']);
      cli(['decision', 'create', '--lead=ws-lead', '--decision-id=P1', '--title=是否发布第 5 客户端？', '--body=第 5 客户端适配已验证，确认是否对外发布。', '--allow-freeform']);

      started = startServer({
        devLeadHome,
        uiToken: apiToken,
        port: 0,
        registerSignals: false,
        exitOnShutdown: false,
        enableAutoUpdate: false,
      });
      await new Promise((r) => (started.server.listening ? r() : started.server.once('listening', r)));
      const urlBase = `http://127.0.0.1:${started.server.address().port}`;
      const auth = { 'X-Sidecar-Token': apiToken };

      // 1. POST /api/decide with spoofed body.harness='antigravity' & empty conversationId MUST preserve owner harness `windsurf`!
      const decideRes = await reqJson(urlBase, '/api/decide', {
        method: 'POST',
        headers: auth,
        body: {
          leadName: 'ws-lead',
          decisionId: 'P1',
          title: '是否发布第 5 客户端？',
          selectedOption: '立即发布',
          harness: 'antigravity',
          conversationId: '',
        },
      });
      assert.equal(decideRes.status, 200, decideRes.text);
      assert.equal(decideRes.json.ok, true);
      assert.equal(decideRes.json.harness, 'windsurf');
      assert.equal(decideRes.json.delivery, 'inbox_queued');
      assert.equal(decideRes.json.result.queued, true);

      // Verify SQLite inbox received the exact decision atomically
      const drained = cli(['inbox-drain', '--lead=ws-lead']);
      assert.equal(drained.ok, true);
      assert.equal(drained.count, 1);
      assert.equal(drained.items[0].message, '[拍板 P1 · 是否发布第 5 客户端？] 立即发布');

      // 2. Also verify alias `codeium` in body.harness on an unbound instance (exercises body.harness normalization + requiresConversationId=false)
      cli(['instance', 'upsert', '--name=ws-unbound']);
      const aliasRes = await reqJson(urlBase, '/api/decide', {
        method: 'POST',
        headers: auth,
        body: {
          leadName: 'ws-unbound',
          decisionId: 'P2',
          title: '别名直传测试',
          selectedOption: '确认',
          harness: 'codeium',
        },
      });
      assert.equal(aliasRes.status, 200, aliasRes.text);
      assert.equal(aliasRes.json.harness, 'windsurf');
      assert.equal(aliasRes.json.delivery, 'inbox_queued');
      const drainedUnbound = cli(['inbox-drain', '--lead=ws-unbound']);
      assert.equal(drainedUnbound.count, 1);
    } finally {
      started?.shutdown();
      rmSync(tmpRoot, { recursive: true, force: true });
    }
  });

  test('kernel-client maps structured errorCode directly to HTTP status codes without regex guessing', async () => {
    assert.equal(inferStatusCode('opaque message', false, 'DECISION_CONFLICT'), 409);
    assert.equal(inferStatusCode('opaque message', false, 'OWNER_CHANGED'), 403);
    assert.equal(inferStatusCode('opaque message', false, 'EVIDENCE_MISSING'), 400);
    assert.equal(inferStatusCode('opaque message', false, 'LEASE_EXPIRED'), 409);
    assert.equal(inferStatusCode('opaque message', false, 'NOT_FOUND'), 404);
    assert.equal(inferStatusCode('opaque message', false, 'INVALID_ARGS'), 400);
    assert.equal(inferStatusCode('opaque message', false, 'DUPLICATE'), 409);
    assert.equal(inferStatusCode('opaque message', false, 'PLUGIN_UNAVAILABLE'), 403);
    assert.equal(inferStatusCode('opaque message', false, 'TIMEOUT'), 504);
    assert.equal(inferStatusCode('opaque message', true, 'INVALID_ARGS'), 504);
    // Fallback only when errorCode is absent
    assert.equal(inferStatusCode('Decision not found: P9', false, ''), 404);
    assert.equal(ERROR_CODE_TO_HTTP_STATUS.DECISION_CONFLICT, 409);

    // End-to-end real core/cli.py structured errorCode propagation
    const tmp = mkdtempSync(join(tmpdir(), 'dev-lead-errcode-'));
    try {
      const client = createKernelClient({ devLeadHome: tmp });
      await assert.rejects(
        () => client.snoozeDecision({ lead: 'ghost', decisionId: 'P99', duration: '15m' }),
        (err) => err.errorCode === 'NOT_FOUND' && err.statusCode === 404,
      );
      await assert.rejects(
        () => client.snoozeDecision({ lead: 'ghost', decisionId: 'P99', duration: 'invalid-dur' }),
        (err) => err.errorCode === 'INVALID_ARGS' && err.statusCode === 400,
      );
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }
  });

  test('serves PWA manifest.webmanifest, mobile.css, render-mobile.js, and 5s server undo receipt state', async () => {
    const tmp = mkdtempSync(join(tmpdir(), 'dev-lead-pwa-'));
    let srv;
    try {
      const cli = join(import.meta.dirname, '..', 'runtime', 'cli.py');
      const runCli = (args) =>
        execFileSync('python3', [cli, '--home', tmp, ...args], { encoding: 'utf-8' });
      runCli(['instance', 'upsert', '--name', 'mobile-demo', '--scope', '移动决策台测试']);
      runCli(['instance', 'claim-owner', '--name', 'mobile-demo', '--session-id', 'sess-mobile-1', '--harness', 'claude']);
      runCli([
        'decision', 'create', '--lead', 'mobile-demo', '--decision-id', 'P1',
        '--title', '是否启用新版本？', '--body', '当前回归测试全部通过\n确认是否立即切换新版本',
        '--opt', 'A*: 立即启用 | 测试全绿', '--opt', 'B: 暂缓',
      ]);

      srv = startServer({ devLeadHome: tmp, uiToken: 'pwa-tok-123', port: 0, enableAutoUpdate: false, registerSignals: false, exitOnShutdown: false });
      await new Promise((resolve) => srv.server.once('listening', resolve));
      const base = `http://127.0.0.1:${srv.server.address().port}`;

      const manifestRes = await fetch(`${base}/manifest.webmanifest`);
      assert.equal(manifestRes.status, 200);
      assert.match(manifestRes.headers.get('content-type') || '', /application\/manifest\+json/i);
      const manifest = await manifestRes.json();
      assert.equal(manifest.display, 'standalone');
      assert.equal(manifest.start_url, '/?view=mobile');

      const htmlRes = await fetch(`${base}/?view=mobile`);
      assert.equal(htmlRes.status, 200);
      const html = await htmlRes.text();
      assert.ok(html.includes('rel="manifest"'));
      assert.ok(html.includes('viewport-fit=cover'));
      assert.ok(html.includes('/styles/mobile.css'));
      assert.ok(html.includes('id="mobile-view"'));

      const cssRes = await fetch(`${base}/styles/mobile.css`);
      assert.equal(cssRes.status, 200);
      const jsRes = await fetch(`${base}/client/render-mobile.js`);
      assert.equal(jsRes.status, 200);

      // Submit decision with idempotent requestId -> verify default atomic resolve + task pushback + 5s undo dual rollback
      const boundTask = JSON.parse(runCli([
        'task', 'create', '--lead', 'mobile-demo', '--code', 'T88', '--title', '移动端原子结单联调',
      ])).task;
      runCli([
        'decision', 'create', '--lead', 'mobile-demo', '--decision-id', 'P2', '--task-id', boundTask.id,
        '--title', '是否切换移动端原子结单？', '--body', '点击拍板瞬间结单并推回任务至进行中，保留 5 秒撤回窗口',
        '--opt', 'A*: 立即切换', '--opt', 'B: 保持现状',
      ]);

      const decSnapBefore = await (await fetch(`${base}/api/decisions?scope=all`, { headers: { 'X-Sidecar-Token': 'pwa-tok-123' } })).json();
      const p2Item = decSnapBefore.decisions.find((d) => d.decisionId === 'P2');
      assert.ok(p2Item);
      assert.equal(p2Item.taskId, boundTask.id);
      assert.equal(p2Item.taskCode, 'T88');
      assert.equal(p2Item.taskTitle, '移动端原子结单联调');

      const ovBefore = await (await fetch(`${base}/api/overview?scope=all`, { headers: { 'X-Sidecar-Token': 'pwa-tok-123' } })).json();
      const t88Before = ovBefore.instances[0].tasks.find((t) => t.id === boundTask.id);
      assert.equal(t88Before.state, 'needs_you');
      assert.equal(t88Before.pendingDecisionId, 'P2');

      const subRes = await fetch(`${base}/api/decide`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Sidecar-Token': 'pwa-tok-123' },
        body: JSON.stringify({
          leadName: 'mobile-demo',
          decisionId: 'P2',
          selectedOption: '立即切换',
          requestId: 'req-pwa-e2e-1',
          expectedVersion: 1,
          undoWindowMs: 5000,
        }),
      });
      assert.equal(subRes.status, 200);
      const subJson = await subRes.json();
      assert.equal(subJson.ok, true);
      assert.equal(subJson.status, 'resolved');
      assert.equal(subJson.task?.state, 'working');
      assert.equal(subJson.deliveryState, 'queued');
      assert.ok(subJson.deliveryId);
      assert.ok(subJson.undoUntilMs > Date.now());

      const undoRes = await fetch(`${base}/api/decisions/undo`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Sidecar-Token': 'pwa-tok-123' },
        body: JSON.stringify({ deliveryId: subJson.deliveryId, reason: 'mobile_undo_test' }),
      });
      assert.equal(undoRes.status, 200);
      const undoJson = await undoRes.json();
      assert.equal(undoJson.ok, true);
      assert.equal(undoJson.delivery.state, 'undone');
      assert.equal(undoJson.decision.status, 'pending');
      assert.equal(undoJson.task?.state, 'needs_you');

      // T56-P2: verify Linear tree CSS/bundle assets and parent->child overview & decision breadcrumbs
      const treeCss = await fetch(`${base}/styles/overview-tree.css`);
      assert.equal(treeCss.status, 200);
      const drawerCss = await fetch(`${base}/styles/overview-drawer.css`);
      assert.equal(drawerCss.status, 200);
      const bundleRes = await fetch(`${base}/app.bundle.js`);
      assert.equal(bundleRes.status, 200);
      const bundleJs = await bundleRes.text();
      assert.ok(bundleJs.includes('overview-tree-model.js'));
      assert.ok(bundleJs.includes('overview-drawer.js'));

      const parentTask = JSON.parse(runCli([
        'task', 'create', '--lead', 'mobile-demo', '--code', 'T90', '--title', '登录重构总需求',
      ])).task;
      const childTask = JSON.parse(runCli([
        'task', 'create', '--lead', 'mobile-demo', '--parent-id', parentTask.id, '--code', 'T90-1', '--title', '退款防重子单',
      ])).task;
      runCli([
        'decision', 'create', '--lead', 'mobile-demo', '--decision-id', 'P9', '--task-id', childTask.id,
        '--title', '退款防重方案确认？', '--body', '确认采用数据库唯一索引还是应用层分布式锁',
        '--opt', 'A*: 唯一索引', '--opt', 'B: 分布式锁',
      ]);

      const decTree = await (await fetch(`${base}/api/decisions?scope=all`, { headers: { 'X-Sidecar-Token': 'pwa-tok-123' } })).json();
      const p9 = decTree.decisions.find((d) => d.decisionId === 'P9');
      assert.ok(p9);
      assert.deepEqual(p9.breadcrumb.map((b) => b.code), ['T90', 'T90-1']);

      const ovTree = await (await fetch(`${base}/api/overview?scope=all`, { headers: { 'X-Sidecar-Token': 'pwa-tok-123' } })).json();
      const t90 = ovTree.instances[0].tasks.find((t) => t.id === parentTask.id);
      assert.equal(t90.depth, 1);
      assert.equal(t90.childStats.total, 1);
      assert.equal(t90.childStats.needsYou, 1);
      assert.equal(t90.subtreeAlerts.needsYou, 1);
      assert.equal(t90.subtreeAlerts.deepestNeedsYouTaskId, childTask.id);
    } finally {
      srv?.shutdown();
      rmSync(tmp, { recursive: true, force: true });
    }
  });
});

