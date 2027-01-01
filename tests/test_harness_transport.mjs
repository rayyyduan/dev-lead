/**
 * Zero-dependency Node test suite for `lib/infra/transport.mjs` + `lib/infra/kernel-client.mjs`:
 *   - Antigravity agentapi direct delivery & automatic SQLite inbox fallback
 *   - Claude / Codex / Cursor atomic SQLite `inbox` writes via `core/cli.py` (NO inbox.jsonl!)
 *   - Non-blocking detached CLI wakeup (`spawn(..., { detached: true, stdio: 'ignore' }).unref()`)
 *     never blocks HTTP, never kills live CLI at 15s, and never duplicates decision delivery
 *   - Node -> Python `core/store.py` (`drain_inbox`) atomic cross-language lossless consumption
 *   - Full HTTP multi-harness `/api/decisions`, `/api/overview`, `/api/decide` & `/api/decision` E2E
 */

import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import {
  chmodSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from 'node:fs';
import { request as httpRequest } from 'node:http';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

import { createKernelClient } from '../plugins/dev-lead-panel/sidecars/panel/lib/infra/kernel-client.mjs';
import {
  SUPPORTED_HARNESSES,
  TRANSPORT_REGISTRY,
  dispatchDecision,
  resolveTransport,
} from '../plugins/dev-lead-panel/sidecars/panel/lib/infra/transport.mjs';
import {
  formatHarnessBadge,
  resetHarnessMetadata,
  setHarnessMetadata,
} from '../plugins/dev-lead-panel/sidecars/panel/client/format.js';
import { startServer } from '../plugins/dev-lead-panel/sidecars/panel/server.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = resolve(__dirname, '..');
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

function runCoreCli(devLeadHome, args) {
  return JSON.parse(
    execFileSync(PY_BIN, [CORE_CLI, `--home=${devLeadHome}`, ...args], { encoding: 'utf-8', env: PY_ENV, timeout: 5_000 }),
  );
}

function drainViaPythonStore(devLeadHome, leadName) {
  const py = `
import json, sys
sys.path.insert(0, ${JSON.stringify(REPO_ROOT)})
from core.schema import open_db
from core.store import drain_inbox
conn = open_db(${JSON.stringify(devLeadHome)})
try:
    print(json.dumps(drain_inbox(conn, ${JSON.stringify(devLeadHome)}, ${JSON.stringify(leadName)}), ensure_ascii=False))
finally:
    conn.close()
`;
  return JSON.parse(execFileSync(PY_BIN, ['-c', py], { encoding: 'utf-8', env: PY_ENV, timeout: 5_000 }));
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
          resolvePromise({ status: res.statusCode, headers: res.headers, text: buf.toString('utf-8'), json });
        });
      },
    );
    req.on('error', reject);
    if (payload !== null) req.write(payload);
    req.end();
  });
}

describe('transport.mjs — resolveTransport, Antigravity agentapi/fallback, and non-blocking SQLite inbox delivery', () => {
  test('resolveTransport maps all 4 harnesses and defaults unknown to antigravity', () => {
    assert.equal(resolveTransport('antigravity').defaultDelivery, 'agentapi');
    assert.equal(resolveTransport('claude').defaultDelivery, 'inbox_queued');
    assert.equal(resolveTransport('codex').defaultDelivery, 'inbox_queued');
    assert.equal(resolveTransport('cursor').defaultDelivery, 'inbox_queued');
    assert.equal(resolveTransport('unknown').harness, 'antigravity');
  });

  test('antigravity sends via agentapi, degrades to SQLite inbox on failure by default, and rejects when DEV_LEAD_INBOX_FALLBACK=0', async () => {
    const home = mkdtempSync(join(tmpdir(), 'dev-lead-agy-trans-'));
    try {
      runCoreCli(home, ['instance', 'upsert', '--name=agy-lead']);
      runCoreCli(home, ['instance', 'claim-owner', '--name=agy-lead', '--session-id=conv-agy-001', '--harness=antigravity']);

      const calls = [];
      const okRes = await dispatchDecision({
        devLeadHome: home,
        leadName: 'agy-lead',
        conversationId: 'conv-agy-001',
        harness: 'antigravity',
        message: '[拍板 P1] 确认',
        decisionId: 'P1',
        asUser: true,
        model: 'gemini-2.5-pro',
        env: {},
        resolveProjectIdFn: async () => 'proj-999',
        execAgentApiFn: async (args, opts) => { calls.push({ args, opts }); return { delivered: true }; },
      });
      assert.equal(okRes.delivery, 'agentapi');
      assert.equal(okRes.projectId, 'proj-999');
      assert.equal(okRes.persistedByKernel, false);
      assert.deepEqual(calls[0].args, ['send-message', '--as-user', '--model=gemini-2.5-pro', 'conv-agy-001', '[拍板 P1] 确认']);

      // Default failure automatically degrades into SQLite inbox (zero lost decisions!)
      const degraded = await dispatchDecision({
        devLeadHome: home,
        leadName: 'agy-lead',
        conversationId: 'conv-agy-001',
        harness: 'antigravity',
        message: '[拍板 P2] 自动降级 SQLite',
        decisionId: 'P2',
        env: {},
        resolveProjectIdFn: async () => undefined,
        execAgentApiFn: async () => { throw new Error('agentapi unavailable'); },
      });
      assert.equal(degraded.delivery, 'inbox_queued');
      assert.equal(degraded.persistedByKernel, true);
      assert.equal(degraded.result.fallback, true);
      assert.ok(degraded.result.inboxId);
      assert.equal(existsSync(join(home, 'agy-lead', 'inbox.jsonl')), false, 'Must write SQLite inbox, never inbox.jsonl');

      const drained = drainViaPythonStore(home, 'agy-lead');
      assert.equal(drained.length, 1);
      assert.equal(drained[0].message, '[拍板 P2] 自动降级 SQLite');
      assert.equal(drainViaPythonStore(home, 'agy-lead').length, 0, 'Second drain must return empty (no duplicates)');

      // Explicit DEV_LEAD_INBOX_FALLBACK=0 propagates error without enqueuing
      await assert.rejects(
        () =>
          dispatchDecision({
            devLeadHome: home,
            leadName: 'agy-lead',
            conversationId: 'conv-agy-001',
            harness: 'antigravity',
            message: '[拍板 P3] 严格报错',
            decisionId: 'P3',
            env: { DEV_LEAD_INBOX_FALLBACK: '0' },
            resolveProjectIdFn: async () => undefined,
            execAgentApiFn: async () => { throw new Error('spawn ENOENT'); },
          }),
        /ENOENT/,
      );
      assert.equal(drainViaPythonStore(home, 'agy-lead').length, 0);
    } finally {
      rmSync(home, { recursive: true, force: true });
    }
  });

  test('claude/codex/cursor atomically write SQLite inbox and detached CLI wakeup is non-blocking with zero double delivery', async () => {
    const home = mkdtempSync(join(tmpdir(), 'dev-lead-cli-trans-'));
    try {
      for (const [lead, sid, h] of [
        ['claude-lead', 'claude-sess-77', 'claude'],
        ['codex-lead', 'codex-thread-88', 'codex'],
        ['cursor-lead', 'cursor-conv-99', 'cursor'],
      ]) {
        runCoreCli(home, ['instance', 'upsert', `--name=${lead}`]);
        runCoreCli(home, ['instance', 'claim-owner', `--name=${lead}`, `--session-id=${sid}`, `--harness=${h}`]);
      }

      // Real slow mock CLI that records argv & sleeps 1.5s: detached wakeup MUST return immediately (< 1s)
      const wakeLog = join(home, 'wake-argv.json');
      const slowMockClaude = makeNodeExecutable(
        home,
        'mock-claude',
        `import { writeFileSync } from 'node:fs';
writeFileSync(${JSON.stringify(wakeLog)}, JSON.stringify(process.argv.slice(2)));
setTimeout(() => {}, 1500);
`,
      );

      const t0 = Date.now();
      const claudeRes = await dispatchDecision({
        devLeadHome: home,
        leadName: 'claude-lead',
        conversationId: 'claude-sess-77',
        harness: 'claude',
        message: '[拍板 P1] 执行方案 A',
        decisionId: 'P1',
        title: '缓存策略',
        selectedOption: '执行方案 A',
        env: { ...process.env, DEV_LEAD_CLAUDE_CLI_DISPATCH: '1', DEV_LEAD_CLAUDE_BIN: slowMockClaude },
      });
      const elapsedMs = Date.now() - t0;
      assert.equal(claudeRes.harness, 'claude');
      assert.equal(claudeRes.delivery, 'inbox_queued');
      assert.equal(claudeRes.result.queued, true);
      assert.equal(claudeRes.result.wakeupSpawned, true);
      assert.ok(claudeRes.result.inboxId);
      assert.ok(elapsedMs < 1200, `Detached wakeup must not block waiting for CLI (took ${elapsedMs}ms)`);
      assert.equal(existsSync(join(home, 'claude-lead', 'inbox.jsonl')), false);

      // Wait briefly for detached mock CLI to write its argv log and verify it received a nudge (NOT duplicated message)
      const waitDeadline = Date.now() + 2000;
      while (!existsSync(wakeLog) && Date.now() < waitDeadline) {
        await new Promise((r) => setTimeout(r, 30));
      }
      assert.equal(existsSync(wakeLog), true, 'Detached mock CLI should have run');
      const argv = JSON.parse(readFileSync(wakeLog, 'utf-8'));
      assert.equal(argv[0], '--resume');
      assert.equal(argv[1], 'claude-sess-77');
      assert.equal(argv[2], '-p');
      assert.ok(!argv[3].includes('[拍板 P1] 执行方案 A'), 'Wakeup nudge must not duplicate exact decision text');

      // Concurrent bursts into codex & cursor SQLite inbox -> drained atomically with ZERO loss!
      const bursts = Array.from({ length: 6 }, (_, i) =>
        dispatchDecision({
          devLeadHome: home,
          leadName: 'cursor-lead',
          conversationId: 'cursor-conv-99',
          harness: 'cursor',
          message: `[拍板 B${i + 1}] 并发消息 ${i + 1}`,
          decisionId: `B${i + 1}`,
        }),
      );
      const settled = await Promise.all(bursts);
      assert.equal(settled.length, 6);
      const drainedCursor = drainViaPythonStore(home, 'cursor-lead');
      assert.equal(drainedCursor.length, 6, 'All 6 concurrent writes must be atomically preserved in SQLite inbox');
      assert.equal(drainViaPythonStore(home, 'cursor-lead').length, 0);

      // Claude inbox also drained atomically once by Python core/store.py
      const drainedClaude = drainViaPythonStore(home, 'claude-lead');
      assert.equal(drainedClaude.length, 1);
      assert.equal(drainedClaude[0].message, '[拍板 P1] 执行方案 A');
      assert.equal(drainViaPythonStore(home, 'claude-lead').length, 0);

      // Codex wakeup passes non-interactive hook-trust & repo-check flags, propagates DEV_LEAD_HOME, and supports extraArgsEnv
      const codexWakeCalls = [];
      const codexWakeRes = await dispatchDecision({
        devLeadHome: home,
        leadName: 'codex-lead',
        conversationId: 'codex-thread-88',
        harness: 'codex',
        message: '[拍板 P2] 唤醒 Codex',
        decisionId: 'P2',
        env: {
          ...process.env,
          DEV_LEAD_CODEX_CLI_DISPATCH: '1',
          DEV_LEAD_CODEX_BIN: '/opt/bin/codex',
          DEV_LEAD_CODEX_WAKEUP_ARGS: '["--json"]',
        },
        spawnWakeupFn: (bin, args, opts) => {
          codexWakeCalls.push({ bin, args, opts });
          return { spawned: true, pid: 7777, command: bin, args };
        },
      });
      assert.equal(codexWakeRes.result.wakeupSpawned, true);
      assert.equal(codexWakeCalls.length, 1);
      assert.equal(codexWakeCalls[0].bin, '/opt/bin/codex');
      assert.equal(codexWakeCalls[0].args[0], 'exec');
      assert.equal(codexWakeCalls[0].args[1], 'resume');
      assert.ok(codexWakeCalls[0].args.includes('--skip-git-repo-check'));
      assert.ok(codexWakeCalls[0].args.includes('--dangerously-bypass-hook-trust'));
      assert.ok(codexWakeCalls[0].args.includes('codex-thread-88'));
      assert.ok(codexWakeCalls[0].args.includes('--json'));
      assert.equal(codexWakeCalls[0].opts.env.DEV_LEAD_HOME, home);
    } finally {
      rmSync(home, { recursive: true, force: true });
    }
  });
});

describe('Multi-harness HTTP Sidecar + SQLite WAL cross-language E2E', () => {
  test('exposes multi-harness metadata, enforces owner harness over spoofed body.harness, and drains via Python store', async () => {
    const tmpRoot = mkdtempSync(join(tmpdir(), 'dev-lead-mh-e2e-'));
    const devLeadHome = join(tmpRoot, 'dev-lead');
    mkdirSync(devLeadHome, { recursive: true });

    const token = 'mh-e2e-token-999';
    const savedExe = process.env.ANTIGRAVITY_AGENTAPI_EXE;
    let started = null;

    try {
      const mockAgyExe = makeNodeExecutable(
        tmpRoot,
        'mock-agy',
        `const args = process.argv.slice(2);
if (args[1] === 'get-conversation-metadata') { console.log(JSON.stringify({ response: { conversationMetadata: { metadata: { projectId: 'proj-agy-1' } } } })); process.exit(0); }
if (args[1] === 'send-message') { console.log(JSON.stringify({ response: { delivered: true } })); process.exit(0); }
process.exit(1);
`,
      );
      process.env.ANTIGRAVITY_AGENTAPI_EXE = mockAgyExe;

      // Seed 4 instances directly into SQLite WAL kernel via core/cli.py
      for (const [name, sid, harness, title] of [
        ['agy-lead', 'conv-agy-e2e-001', 'antigravity', '是否发布桌面版？'],
        ['claude-lead', 'claude-sess-e2e-001', 'claude', '确认缓存策略？'],
        ['codex-lead', 'codex-thread-e2e-001', 'codex', '数据库迁移时机？'],
        ['cursor-lead', 'cursor-conv-e2e-001', 'cursor', 'UI 组件库升级？'],
      ]) {
        runCoreCli(devLeadHome, ['instance', 'upsert', `--name=${name}`]);
        runCoreCli(devLeadHome, ['instance', 'claim-owner', `--name=${name}`, `--session-id=${sid}`, `--harness=${harness}`, `--cwd=${tmpRoot}`]);
        runCoreCli(devLeadHome, ['decision', 'create', `--lead=${name}`, '--decision-id=P1', `--title=${title}`, '--body=多端唤醒联调测试需要确认当前方案。', '--allow-freeform']);
      }

      started = startServer({
        devLeadHome,
        uiToken: token,
        port: 0,
        registerSignals: false,
        exitOnShutdown: false,
        enableAutoUpdate: false,
      });
      await new Promise((r) => (started.server.listening ? r() : started.server.once('listening', r)));
      const baseUrl = `http://127.0.0.1:${started.server.address().port}`;
      const auth = { 'X-Sidecar-Token': token };

      // Verify multi-harness exposure on /api/decisions & /api/overview
      const decRes = await reqJson(baseUrl, '/api/decisions?scope=all', { headers: auth });
      assert.equal(decRes.status, 200);
      assert.deepEqual(Object.fromEntries(decRes.json.instances.map((i) => [i.name, i.harness])), {
        'agy-lead': 'antigravity',
        'claude-lead': 'claude',
        'codex-lead': 'codex',
        'cursor-lead': 'cursor',
      });

      const ovRes = await reqJson(baseUrl, '/api/overview?scope=all', { headers: auth });
      assert.equal(ovRes.status, 200);
      assert.deepEqual(Object.fromEntries(ovRes.json.instances.map((i) => [i.name, i.harness])), {
        'agy-lead': 'antigravity',
        'claude-lead': 'claude',
        'codex-lead': 'codex',
        'cursor-lead': 'cursor',
      });

      // Antigravity ignores spoofed body.harness='cursor'
      const agyPost = await reqJson(baseUrl, '/api/decide', {
        method: 'POST',
        headers: auth,
        body: { leadName: 'agy-lead', decisionId: 'P1', title: '是否发布桌面版？', selectedOption: '发布', harness: 'cursor' },
      });
      assert.equal(agyPost.status, 200);
      assert.equal(agyPost.json.harness, 'antigravity');
      assert.equal(agyPost.json.delivery, 'agentapi');
      assert.equal(agyPost.json.projectId, 'proj-agy-1');

      // Claude ignores spoofed body.harness='antigravity' and enqueues into SQLite inbox
      const claudePost = await reqJson(baseUrl, '/api/decision', {
        method: 'POST',
        headers: auth,
        body: { leadName: 'claude-lead', decisionId: 'P1', title: '确认缓存策略？', selectedOption: '使用 Redis', note: '先灰度 10%', harness: 'antigravity' },
      });
      assert.equal(claudePost.status, 200);
      assert.equal(claudePost.json.harness, 'claude');
      assert.equal(claudePost.json.delivery, 'inbox_queued');

      const codexPost = await reqJson(baseUrl, '/api/decide', {
        method: 'POST',
        headers: auth,
        body: { leadName: 'codex-lead', decisionId: 'P1', title: '数据库迁移时机？', selectedOption: '凌晨低峰' },
      });
      assert.equal(codexPost.status, 200);
      assert.equal(codexPost.json.delivery, 'inbox_queued');

      const cursorPost = await reqJson(baseUrl, '/api/decide', {
        method: 'POST',
        headers: auth,
        body: { leadName: 'cursor-lead', decisionId: 'P1', title: 'UI 组件库升级？', selectedOption: '升级 v2' },
      });
      assert.equal(cursorPost.status, 200);
      assert.equal(cursorPost.json.delivery, 'inbox_queued');

      // Python core/store.py atomically drains all 3 SQLite inbox queues with zero duplicates
      const c1 = drainViaPythonStore(devLeadHome, 'claude-lead');
      assert.equal(c1.length, 1);
      assert.equal(c1[0].message, '[拍板 P1 · 确认缓存策略？] 使用 Redis；补充：先灰度 10%');
      assert.equal(drainViaPythonStore(devLeadHome, 'claude-lead').length, 0);

      const x1 = drainViaPythonStore(devLeadHome, 'codex-lead');
      assert.equal(x1.length, 1);
      assert.equal(x1[0].message, '[拍板 P1 · 数据库迁移时机？] 凌晨低峰');
      assert.equal(drainViaPythonStore(devLeadHome, 'codex-lead').length, 0);

      const u1 = drainViaPythonStore(devLeadHome, 'cursor-lead');
      assert.equal(u1.length, 1);
      assert.equal(u1[0].message, '[拍板 P1 · UI 组件库升级？] 升级 v2');
      assert.equal(drainViaPythonStore(devLeadHome, 'cursor-lead').length, 0);

      // Events audit table recorded decision_sent via kernelClient
      const client = createKernelClient({ devLeadHome });
      const evRes = await client.listEvents({ lead: 'claude-lead', limit: 5 });
      assert.equal(evRes.events[0].type, 'decision_sent');
      assert.equal(evRes.events[0].delivery, 'inbox_queued');
    } finally {
      if (savedExe === undefined) delete process.env.ANTIGRAVITY_AGENTAPI_EXE;
      else process.env.ANTIGRAVITY_AGENTAPI_EXE = savedExe;
      started?.shutdown();
      rmSync(tmpRoot, { recursive: true, force: true });
    }
  });
});

describe('Declarative 5th harness plugin — snapshot badge metadata & transportSpec routing (zero core edits)', () => {
  test('auto-discovers virtual 5th client windsurf for panel badges and transport routing with detached wakeup', async () => {
    const tmpHome = mkdtempSync(join(tmpdir(), 'dev-lead-fifth-harness-'));
    try {
      // Builtin registry is dynamically populated from plugins/builtin/harness-*/ manifests
      assert.deepEqual([...SUPPORTED_HARNESSES].sort(), ['antigravity', 'claude', 'codex', 'cursor']);
      assert.equal(TRANSPORT_REGISTRY.claude.transportSpec.envFlag, 'DEV_LEAD_CLAUDE_CLI_DISPATCH');
      assert.equal(TRANSPORT_REGISTRY.codex.transportSpec.envFlag, 'DEV_LEAD_CODEX_CLI_DISPATCH');

      // Seed a virtual 5th harness plugin under $DEV_LEAD_HOME/plugins/harness-windsurf/
      const wsDir = join(tmpHome, 'plugins', 'harness-windsurf');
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
                    envFlag: 'DEV_LEAD_WINDSURF_CLI_DISPATCH',
                    binEnv: 'DEV_LEAD_WINDSURF_BIN',
                    defaultCmd: 'windsurf',
                    wakeupArgs: ['--resume', '{sessionId}', '--nudge', '{nudge}'],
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

      // Kernel CLI normalizes windsurf, syncs plugin, and emits declarative `harnesses` in snapshots
      const env = { ...PY_ENV, DEV_LEAD_HOME: tmpHome };
      const runCliWithEnv = (args) =>
        JSON.parse(execFileSync(PY_BIN, [CORE_CLI, `--home=${tmpHome}`, ...args], { encoding: 'utf-8', env, timeout: 5_000 }));

      runCliWithEnv(['plugin', 'sync']);
      runCliWithEnv(['instance', 'upsert', '--name=ws-lead']);
      runCliWithEnv(['instance', 'claim-owner', '--name=ws-lead', '--session-id=ws-sess-55', '--harness=codeium']);
      runCliWithEnv(['decision', 'create', '--lead=ws-lead', '--decision-id=P1', '--title=启用第 5 端插件？', '--body=第 5 客户端传输驱动已就绪，请确认启用。', '--allow-freeform']);

      const decSnap = runCliWithEnv(['decisions-snapshot', '--scope=all']);
      const ovSnap = runCliWithEnv(['overview-snapshot', '--scope=all']);

      assert.equal(decSnap.harnesses.windsurf.badge.label, 'Windsurf');
      assert.equal(decSnap.harnesses.windsurf.transportSpec.envFlag, 'DEV_LEAD_WINDSURF_CLI_DISPATCH');
      assert.equal(decSnap.instances[0].harness, 'windsurf');
      assert.deepEqual(decSnap.instances[0].harnessBadge, { id: 'windsurf', label: 'Windsurf', tone: 'windsurf' });
      assert.equal(ovSnap.harnesses.windsurf.badge.label, 'Windsurf');
      assert.equal(ovSnap.instances[0].harness, 'windsurf');

      // 1) Panel formatHarnessBadge driven by snapshot metadata (including alias, direct badge object, and hidden antigravity)
      assert.deepEqual(formatHarnessBadge('windsurf', decSnap.harnesses), { id: 'windsurf', label: 'Windsurf', tone: 'windsurf' });
      assert.deepEqual(formatHarnessBadge('codeium', decSnap.harnesses), { id: 'windsurf', label: 'Windsurf', tone: 'windsurf' });
      assert.deepEqual(formatHarnessBadge(decSnap.instances[0]), { id: 'windsurf', label: 'Windsurf', tone: 'windsurf' });
      assert.equal(formatHarnessBadge('antigravity', decSnap.harnesses), null);
      assert.equal(formatHarnessBadge('unknown-tool', decSnap.harnesses), null);

      setHarnessMetadata(decSnap.harnesses);
      try {
        assert.deepEqual(formatHarnessBadge('windsurf'), { id: 'windsurf', label: 'Windsurf', tone: 'windsurf' });
        assert.deepEqual(formatHarnessBadge('codeium'), { id: 'windsurf', label: 'Windsurf', tone: 'windsurf' });
      } finally {
        resetHarnessMetadata();
      }
      // After reset, legacy snapshot fallback still works cleanly for old snapshots without `harnesses`
      assert.deepEqual(formatHarnessBadge('claude'), { id: 'claude', label: 'Claude' });
      assert.equal(formatHarnessBadge('windsurf'), null);

      // 2) Transport routing resolves 5th harness from snapshot OR disk manifest and spawns manifest-templated wakeup
      assert.equal(TRANSPORT_REGISTRY.antigravity.transportSpec.requiresConversationId, true);
      assert.equal(TRANSPORT_REGISTRY.claude.transportSpec.requiresConversationId, false);
      const fromSnap = resolveTransport('windsurf', { harnessSpecs: decSnap.harnesses });
      assert.equal(fromSnap.harness, 'windsurf');
      assert.equal(fromSnap.defaultDelivery, 'inbox_queued');
      assert.equal(fromSnap.transportSpec.requiresConversationId, false);

      const fromDiskAlias = resolveTransport('codeium', { devLeadHome: tmpHome });
      assert.equal(fromDiskAlias.harness, 'windsurf');
      assert.equal(fromDiskAlias.transportSpec.defaultCmd, 'windsurf');
      assert.equal(fromDiskAlias.transportSpec.requiresConversationId, false);

      const wakeCalls = [];
      const dispatched = await dispatchDecision({
        devLeadHome: tmpHome,
        leadName: 'ws-lead',
        conversationId: 'ws-sess-55',
        harness: 'codeium',
        harnessSpecs: decSnap.harnesses,
        message: '[拍板 P1] 确认接入 Windsurf',
        decisionId: 'P1',
        env: { ...env, DEV_LEAD_WINDSURF_CLI_DISPATCH: '1', DEV_LEAD_WINDSURF_BIN: '/opt/bin/windsurf-cli' },
        spawnWakeupFn: (bin, args) => {
          wakeCalls.push({ bin, args });
          return { spawned: true, pid: 4242, command: bin, args };
        },
      });
      assert.equal(dispatched.harness, 'windsurf');
      assert.equal(dispatched.delivery, 'inbox_queued');
      assert.equal(dispatched.result.queued, true);
      assert.equal(dispatched.result.wakeupSpawned, true);
      assert.equal(dispatched.result.wakeupCommand, '/opt/bin/windsurf-cli');
      assert.equal(wakeCalls.length, 1);
      assert.equal(wakeCalls[0].bin, '/opt/bin/windsurf-cli');
      assert.equal(wakeCalls[0].args[0], '--resume');
      assert.equal(wakeCalls[0].args[1], 'ws-sess-55');
      assert.equal(wakeCalls[0].args[2], '--nudge');

      const drained = drainViaPythonStore(tmpHome, 'ws-lead');
      assert.equal(drained.length, 1);
      assert.equal(drained[0].message, '[拍板 P1] 确认接入 Windsurf');
    } finally {
      resetHarnessMetadata();
      rmSync(tmpHome, { recursive: true, force: true });
    }
  });
});

