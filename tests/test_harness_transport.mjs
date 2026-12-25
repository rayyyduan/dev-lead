/**
 * Zero-dependency Node test suite for Multi-Harness Transport (`HarnessTransport`),
 * structured `.owner.json` / `inbox.jsonl` persistence, HTTP `/api/decide` + `/api/decisions`
 * + `/api/overview` multi-harness exposure, and Node -> Python Hook cross-language E2E verification.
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
  statSync,
  writeFileSync,
} from 'node:fs';
import { request as httpRequest } from 'node:http';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

import { readRecentAuditEvents } from '../plugins/dev-lead-panel/sidecars/panel/lib/infra/audit-log.mjs';
import {
  appendInboxMessage,
  normalizeHarness,
  readInstanceOwnerMeta,
  resolveInboxPath,
} from '../plugins/dev-lead-panel/sidecars/panel/lib/infra/fs-store.mjs';
import {
  dispatchDecision,
  resolveTransport,
} from '../plugins/dev-lead-panel/sidecars/panel/lib/infra/harness-transport.mjs';
import { createDirectoryWatcher } from '../plugins/dev-lead-panel/sidecars/panel/lib/infra/watcher.mjs';
import { startServer } from '../plugins/dev-lead-panel/sidecars/panel/server.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = resolve(__dirname, '..');
const HOOK_SCRIPT = join(REPO_ROOT, 'hooks', 'dev-lead-hook.py');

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

function runPythonHook({ harness, payload, devLeadHome }) {
  const out = execFileSync('python3', [HOOK_SCRIPT, '--harness', harness], {
    input: JSON.stringify(payload),
    encoding: 'utf-8',
    env: {
      ...process.env,
      DEV_LEAD_HOME: devLeadHome,
    },
    timeout: 5_000,
  }).trim();
  return out ? JSON.parse(out) : {};
}

describe('fs-store.mjs — readInstanceOwnerMeta & appendInboxMessage', () => {
  test('reads .owner.json with harness validation and falls back to legacy .owner cleanly', () => {
    const home = mkdtempSync(join(tmpdir(), 'dev-lead-owner-meta-'));
    try {
      // 1. Structured .owner.json takes priority over legacy .owner
      const claudeDir = join(home, 'claude-lead');
      mkdirSync(claudeDir, { recursive: true });
      writeFileSync(join(claudeDir, '.owner'), 'legacy-id\n', 'utf-8');
      writeFileSync(
        join(claudeDir, '.owner.json'),
        JSON.stringify({
          conversationId: 'claude-sess-101',
          harness: 'claude',
          cwd: '/workspace/app',
          updatedAt: '2026-12-25T03:00:00Z',
        }) + '\n',
        'utf-8',
      );
      assert.deepEqual(readInstanceOwnerMeta(home, 'claude-lead'), {
        conversationId: 'claude-sess-101',
        harness: 'claude',
        cwd: '/workspace/app',
        updatedAt: '2026-12-25T03:00:00Z',
      });

      // 2. Invalid harness inside .owner.json falls back to 'antigravity'
      const badHarnessDir = join(home, 'weird-ide');
      mkdirSync(badHarnessDir, { recursive: true });
      writeFileSync(
        join(badHarnessDir, '.owner.json'),
        JSON.stringify({ conversationId: 'conv-weird-1', harness: 'vim-ai', cwd: '/tmp' }),
        'utf-8',
      );
      assert.deepEqual(readInstanceOwnerMeta(home, 'weird-ide'), {
        conversationId: 'conv-weird-1',
        harness: 'antigravity',
        cwd: '/tmp',
        updatedAt: '',
      });

      // 3. Corrupt .owner.json falls back to legacy .owner with harness='antigravity'
      const corruptDir = join(home, 'corrupt-lead');
      mkdirSync(corruptDir, { recursive: true });
      writeFileSync(join(corruptDir, '.owner'), 'conv-legacy-202\n', 'utf-8');
      writeFileSync(join(corruptDir, '.owner.json'), '{not-valid-json', 'utf-8');
      assert.deepEqual(readInstanceOwnerMeta(home, 'corrupt-lead'), {
        conversationId: 'conv-legacy-202',
        harness: 'antigravity',
        cwd: '',
        updatedAt: '',
      });

      // 4. Missing .owner.json falls back to legacy .owner
      const legacyDir = join(home, 'legacy-lead');
      mkdirSync(legacyDir, { recursive: true });
      writeFileSync(join(legacyDir, '.owner'), 'conv-agy-303\n', 'utf-8');
      assert.deepEqual(readInstanceOwnerMeta(home, 'legacy-lead'), {
        conversationId: 'conv-agy-303',
        harness: 'antigravity',
        cwd: '',
        updatedAt: '',
      });

      // 5. Partial .owner.json (missing conversationId) inherits conversationId from .owner while keeping harness
      const partialDir = join(home, 'codex-partial');
      mkdirSync(partialDir, { recursive: true });
      writeFileSync(join(partialDir, '.owner'), 'codex-thread-404\n', 'utf-8');
      writeFileSync(join(partialDir, '.owner.json'), JSON.stringify({ harness: 'CODEX' }), 'utf-8');
      assert.deepEqual(readInstanceOwnerMeta(home, 'codex-partial'), {
        conversationId: 'codex-thread-404',
        harness: 'codex',
        cwd: '',
        updatedAt: '',
      });

      // 6. Invalid lead names safely return empty default metadata
      for (const badName of ['../escape', '.hidden', 'a/b', '']) {
        assert.deepEqual(readInstanceOwnerMeta(home, badName), {
          conversationId: '',
          harness: 'antigravity',
          cwd: '',
          updatedAt: '',
        });
      }

      // 7. normalizeHarness checks canonical set strictly
      assert.equal(normalizeHarness('antigravity'), 'antigravity');
      assert.equal(normalizeHarness('CLAUDE'), 'claude');
      assert.equal(normalizeHarness('codex'), 'codex');
      assert.equal(normalizeHarness('Cursor'), 'cursor');
      assert.equal(normalizeHarness('unknown'), 'antigravity');
      assert.equal(normalizeHarness(null), 'antigravity');
    } finally {
      rmSync(home, { recursive: true, force: true });
    }
  });

  test('appendInboxMessage writes single-line 0600 JSONL aligned with Python Hook and rejects invalid input', () => {
    const home = mkdtempSync(join(tmpdir(), 'dev-lead-inbox-store-'));
    try {
      const entry = appendInboxMessage(home, 'cursor-lead', {
        decisionId: 'P1',
        title: '是否合并 PR？',
        selectedOption: '立即合并',
        note: 'line1\nline2',
        message: '[拍板 P1 · 是否合并 PR？] 立即合并；补充：line1\nline2',
        conversationId: 'cursor-conv-001',
        harness: 'cursor',
        ts: 1_766_630_000_000,
      });

      const inboxPath = resolveInboxPath(home, 'cursor-lead');
      assert.ok(inboxPath && existsSync(inboxPath));
      assert.equal(statSync(inboxPath).mode & 0o777, 0o600);

      const rawLines = readFileSync(inboxPath, 'utf-8').trim().split('\n');
      assert.equal(rawLines.length, 1);
      const parsed = JSON.parse(rawLines[0]);
      assert.equal(parsed.id, entry.id);
      assert.ok(parsed.id.length > 0);
      assert.equal(parsed.ts, 1_766_630_000_000);
      assert.equal(parsed.iso, new Date(1_766_630_000_000).toISOString());
      assert.equal(parsed.createdAt, parsed.iso);
      assert.equal(parsed.leadName, 'cursor-lead');
      assert.equal(parsed.decisionId, 'P1');
      assert.equal(parsed.title, '是否合并 PR？');
      assert.equal(parsed.selectedOption, '立即合并');
      assert.equal(parsed.note, 'line1\nline2');
      assert.equal(parsed.message, '[拍板 P1 · 是否合并 PR？] 立即合并；补充：line1\nline2');
      assert.equal(parsed.source, 'panel');

      assert.throws(() => appendInboxMessage(home, '../evil', { message: 'nope' }));
      assert.throws(() => appendInboxMessage(home, 'cursor-lead', { message: '   ' }));
    } finally {
      rmSync(home, { recursive: true, force: true });
    }
  });
});

describe('harness-transport.mjs — resolveTransport & dispatchDecision across 4 harnesses', () => {
  test('resolveTransport returns matching adapter and defaults unknown harness to antigravity', () => {
    assert.equal(resolveTransport('antigravity').harness, 'antigravity');
    assert.equal(resolveTransport('antigravity').defaultDelivery, 'agentapi');
    assert.equal(resolveTransport('claude').harness, 'claude');
    assert.equal(resolveTransport('claude').defaultDelivery, 'inbox_queued');
    assert.equal(resolveTransport('codex').harness, 'codex');
    assert.equal(resolveTransport('codex').defaultDelivery, 'inbox_queued');
    assert.equal(resolveTransport('cursor').harness, 'cursor');
    assert.equal(resolveTransport('cursor').defaultDelivery, 'inbox_queued');
    assert.equal(resolveTransport('something-else').harness, 'antigravity');
  });

  test('antigravity keeps default 502 error propagation and only degrades to inbox when DEV_LEAD_INBOX_FALLBACK=1', async () => {
    const home = mkdtempSync(join(tmpdir(), 'dev-lead-agy-transport-'));
    try {
      const calls = [];
      const okRes = await dispatchDecision({
        devLeadHome: home,
        leadName: 'agy-lead',
        conversationId: 'conv-agy-001',
        harness: 'antigravity',
        message: '[拍板 P1] 确认',
        decisionId: 'P1',
        title: '标题',
        asUser: true,
        model: 'gemini-2.5-pro',
        env: {},
        resolveProjectIdFn: async () => 'proj-999',
        execAgentApiFn: async (args, opts) => {
          calls.push({ args, opts });
          return { delivered: true };
        },
      });
      assert.equal(okRes.harness, 'antigravity');
      assert.equal(okRes.delivery, 'agentapi');
      assert.equal(okRes.projectId, 'proj-999');
      assert.deepEqual(calls[0], {
        args: ['send-message', '--as-user', '--model=gemini-2.5-pro', 'conv-agy-001', '[拍板 P1] 确认'],
        opts: { projectId: 'proj-999' },
      });

      // Preserve asUser: false -> --title=... flag behavior
      await dispatchDecision({
        devLeadHome: home,
        leadName: 'agy-lead',
        conversationId: 'conv-agy-001',
        harness: 'antigravity',
        message: '[拍板 P1B] 系统通知',
        title: '系统标题',
        asUser: false,
        projectId: 'proj-explicit',
        env: {},
        execAgentApiFn: async (args, opts) => {
          calls.push({ args, opts });
          return { delivered: true };
        },
      });
      assert.deepEqual(calls[1], {
        args: ['send-message', '--title=系统标题', 'conv-agy-001', '[拍板 P1B] 系统通知'],
        opts: { projectId: 'proj-explicit' },
      });

      // Default failure MUST reject (preserves 502 + dedup lock release) and NOT write inbox.jsonl
      await assert.rejects(
        () =>
          dispatchDecision({
            devLeadHome: home,
            leadName: 'agy-lead',
            conversationId: 'conv-agy-001',
            harness: 'antigravity',
            message: '[拍板 P2] 失败测试',
            decisionId: 'P2',
            env: {},
            resolveProjectIdFn: async () => undefined,
            execAgentApiFn: async () => {
              throw Object.assign(new Error('spawn agentapi ENOENT'), { code: 'ENOENT', exitCode: 1 });
            },
          }),
        /ENOENT/,
      );
      assert.equal(existsSync(resolveInboxPath(home, 'agy-lead')), false);

      // Explicit DEV_LEAD_INBOX_FALLBACK=1 degrades cleanly to inbox_queued
      const fallbackRes = await dispatchDecision({
        devLeadHome: home,
        leadName: 'agy-lead',
        conversationId: 'conv-agy-001',
        harness: 'antigravity',
        message: '[拍板 P2] 降级入队',
        decisionId: 'P2',
        env: { DEV_LEAD_INBOX_FALLBACK: '1' },
        resolveProjectIdFn: async () => undefined,
        execAgentApiFn: async () => {
          throw Object.assign(new Error('spawn agentapi ENOENT'), { code: 'ENOENT', exitCode: 1 });
        },
      });
      assert.equal(fallbackRes.harness, 'antigravity');
      assert.equal(fallbackRes.delivery, 'inbox_queued');
      assert.equal(fallbackRes.result.fallback, true);
      assert.equal(existsSync(resolveInboxPath(home, 'agy-lead')), true);
    } finally {
      rmSync(home, { recursive: true, force: true });
    }
  });

  test('claude and codex default to inbox_queued, support opt-in cli_resume, and degrade safely on CLI error', async () => {
    const home = mkdtempSync(join(tmpdir(), 'dev-lead-cli-transport-'));
    try {
      const cliCalls = [];
      const fakeCli = async (bin, args) => {
        cliCalls.push({ bin, args });
        return { stdout: 'resumed ok', stderr: '', exitCode: 0 };
      };

      // Claude opt-in CLI dispatch (unit mock)
      const claudeCliRes = await dispatchDecision({
        devLeadHome: home,
        leadName: 'claude-lead',
        conversationId: 'claude-sess-77',
        harness: 'claude',
        message: '[拍板 P1] 执行方案 A',
        decisionId: 'P1',
        env: { DEV_LEAD_CLAUDE_CLI_DISPATCH: '1' },
        execCliFn: fakeCli,
      });
      assert.equal(claudeCliRes.harness, 'claude');
      assert.equal(claudeCliRes.delivery, 'cli_resume');
      assert.deepEqual(cliCalls[0], {
        bin: 'claude',
        args: ['--resume', 'claude-sess-77', '-p', '[拍板 P1] 执行方案 A'],
      });

      // Real subprocess execution via DEV_LEAD_CLAUDE_BIN exercises execCliCommand end-to-end
      const mockClaudeBin = join(home, 'mock-claude.mjs');
      writeFileSync(
        mockClaudeBin,
        `#!/usr/bin/env node
console.log(JSON.stringify({ argv: process.argv.slice(2) }));
`,
        'utf-8',
      );
      chmodSync(mockClaudeBin, 0o755);
      const realSubprocessRes = await dispatchDecision({
        devLeadHome: home,
        leadName: 'claude-lead',
        conversationId: 'claude-sess-subproc',
        harness: 'claude',
        message: '[拍板 P1S] 真实子进程',
        decisionId: 'P1S',
        cwd: home,
        env: { ...process.env, DEV_LEAD_CLAUDE_CLI_DISPATCH: '1', DEV_LEAD_CLAUDE_BIN: mockClaudeBin },
      });
      assert.equal(realSubprocessRes.delivery, 'cli_resume');
      assert.deepEqual(JSON.parse(realSubprocessRes.result.stdout).argv, [
        '--resume',
        'claude-sess-subproc',
        '-p',
        '[拍板 P1S] 真实子进程',
      ]);

      // Codex opt-in CLI dispatch
      const codexCliRes = await dispatchDecision({
        devLeadHome: home,
        leadName: 'codex-lead',
        conversationId: 'codex-thread-88',
        harness: 'codex',
        message: '[拍板 P2] 执行方案 B',
        decisionId: 'P2',
        env: { DEV_LEAD_CODEX_CLI_DISPATCH: '1' },
        execCliFn: fakeCli,
      });
      assert.equal(codexCliRes.harness, 'codex');
      assert.equal(codexCliRes.delivery, 'cli_resume');
      assert.deepEqual(cliCalls[1], {
        bin: 'codex',
        args: ['exec', 'resume', 'codex-thread-88', '[拍板 P2] 执行方案 B'],
      });

      // Claude CLI failure gracefully degrades to inbox.jsonl so decision is never lost
      const claudeDegraded = await dispatchDecision({
        devLeadHome: home,
        leadName: 'claude-lead',
        conversationId: 'claude-sess-77',
        harness: 'claude',
        message: '[拍板 P3] CLI 失败回退',
        decisionId: 'P3',
        env: { DEV_LEAD_CLAUDE_CLI_DISPATCH: '1' },
        execCliFn: async () => {
          throw new Error('spawn claude ENOENT');
        },
      });
      assert.equal(claudeDegraded.harness, 'claude');
      assert.equal(claudeDegraded.delivery, 'inbox_queued');
      assert.equal(claudeDegraded.result.fallback, true);
      assert.equal(existsSync(resolveInboxPath(home, 'claude-lead')), true);
    } finally {
      rmSync(home, { recursive: true, force: true });
    }
  });
});

describe('watcher.mjs — inbox.jsonl SSE echo suppression', () => {
  test('ignores inbox.jsonl writes inside instance directory while still watching state.md', async () => {
    const home = mkdtempSync(join(tmpdir(), 'dev-lead-watch-inbox-'));
    const instDir = join(home, 'claude-lead');
    mkdirSync(instDir, { recursive: true });
    writeFileSync(join(instDir, 'state.md'), '# claude-lead\n', 'utf-8');

    let events = 0;
    const watcher = createDirectoryWatcher(
      home,
      () => {
        events += 1;
      },
      { debounceMs: 40, forceNonRecursive: true },
    );
    try {
      await new Promise((r) => setTimeout(r, 80));
      events = 0;

      appendInboxMessage(home, 'claude-lead', {
        decisionId: 'P1',
        message: '[拍板 P1] 静默入队',
      });
      writeFileSync(join(instDir, '.inbox.jsonl.1234.tmp'), 'tmp\n', 'utf-8');
      await new Promise((r) => setTimeout(r, 110));
      assert.equal(events, 0, 'inbox.jsonl writes must not trigger SSE self-echo');

      writeFileSync(join(instDir, 'state.md'), '# claude-lead\n\n## 待拍板\n- （无）\n', 'utf-8');
      await new Promise((r) => setTimeout(r, 110));
      assert.ok(events >= 1, 'state.md updates must still trigger watcher');
    } finally {
      watcher.close();
      rmSync(home, { recursive: true, force: true });
    }
  });
});

describe('Multi-harness Sidecar HTTP + Node -> Python Hook cross-language end-to-end', () => {
  test('exposes harness in /api/decisions & /api/overview, dispatches claude/codex/cursor via inbox_queued, and drains cleanly via Python hooks without duplicates', async () => {
    const tmpRoot = mkdtempSync(join(tmpdir(), 'dev-lead-multi-harness-e2e-'));
    const devLeadHome = join(tmpRoot, 'dev-lead');
    mkdirSync(devLeadHome, { recursive: true });

    const token = 'multi-harness-e2e-token-123';
    const savedAgentApiExe = process.env.ANTIGRAVITY_AGENTAPI_EXE;
    let started = null;

    try {
      // 1. Seed legacy Antigravity instance (.owner only) + mock agentapi binary
      const agyDir = join(devLeadHome, 'agy-lead');
      mkdirSync(agyDir, { recursive: true });
      writeFileSync(join(agyDir, '.owner'), 'conv-agy-e2e-001\n', 'utf-8');
      writeFileSync(
        join(agyDir, 'state.md'),
        [
          '# agy-lead',
          '',
          '## 待拍板',
          '- **P1 · 是否发布桌面版？** `since:2026-12-25 01:00`',
          '  - 选项：★ 发布 | 暂缓',
          '',
        ].join('\n'),
        'utf-8',
      );

      const mockAgyExe = join(tmpRoot, 'mock-agy.mjs');
      writeFileSync(
        mockAgyExe,
        `#!/usr/bin/env node
const args = process.argv.slice(2);
if (args[1] === 'get-conversation-metadata') {
  console.log(JSON.stringify({ response: { conversationMetadata: { metadata: { projectId: 'proj-agy-1' } } } }));
  process.exit(0);
}
if (args[1] === 'send-message') {
  console.log(JSON.stringify({ response: { delivered: true } }));
  process.exit(0);
}
process.exit(1);
`,
        'utf-8',
      );
      chmodSync(mockAgyExe, 0o755);
      process.env.ANTIGRAVITY_AGENTAPI_EXE = mockAgyExe;

      // 2. Bind Claude Code, Codex, and Cursor instances using the REAL Python Hook (tests Python -> Node .owner.json)
      const claudeBind = runPythonHook({
        harness: 'claude',
        devLeadHome,
        payload: {
          hook_event_name: 'UserPromptSubmit',
          session_id: 'claude-sess-e2e-001',
          cwd: tmpRoot,
          prompt: '/dev-lead claude-lead',
        },
      });
      assert.ok(claudeBind.hookSpecificOutput?.additionalContext?.includes('claude-lead'));
      writeFileSync(
        join(devLeadHome, 'claude-lead', 'state.md'),
        [
          '# claude-lead',
          '',
          '## 待拍板',
          '- **P1 · 确认缓存策略？** `since:2026-12-25 02:00`',
          '  - 选项：★ 使用 Redis | 保持本地内存',
          '',
        ].join('\n'),
        'utf-8',
      );

      const codexBind = runPythonHook({
        harness: 'codex',
        devLeadHome,
        payload: {
          hook_event_name: 'UserPromptSubmit',
          thread_id: 'codex-thread-e2e-001',
          cwd: tmpRoot,
          prompt: '/dev-lead codex-lead',
        },
      });
      assert.ok(codexBind.additionalContext?.includes('codex-lead'));
      writeFileSync(
        join(devLeadHome, 'codex-lead', 'state.md'),
        [
          '# codex-lead',
          '',
          '## 待拍板',
          '- **P1 · 数据库迁移时机？** `since:2026-12-25 02:10`',
          '  - 选项：★ 凌晨低峰 | 立即执行',
          '',
        ].join('\n'),
        'utf-8',
      );

      const cursorBind = runPythonHook({
        harness: 'cursor',
        devLeadHome,
        payload: {
          hook_event_name: 'beforeSubmitPrompt',
          conversation_id: 'cursor-conv-e2e-001',
          workspace_roots: [tmpRoot],
          prompt: '/dev-lead cursor-lead',
        },
      });
      assert.ok(cursorBind.additional_context?.includes('cursor-lead'));
      writeFileSync(
        join(devLeadHome, 'cursor-lead', 'state.md'),
        [
          '# cursor-lead',
          '',
          '## 待拍板',
          '- **P1 · UI 组件库升级？** `since:2026-12-25 02:20`',
          '  - 选项：★ 升级 v2 | 维持现状',
          '',
        ].join('\n'),
        'utf-8',
      );

      // 3. Start Node Sidecar server
      started = startServer({
        devLeadHome,
        uiToken: token,
        port: 0,
        registerSignals: false,
        exitOnShutdown: false,
        enableAutoUpdate: false,
      });
      await new Promise((resolveListening) => {
        if (started.server.listening) resolveListening();
        else started.server.once('listening', resolveListening);
      });
      const baseUrl = `http://127.0.0.1:${started.server.address().port}`;
      const authHeaders = { 'X-Sidecar-Token': token };

      // 4. Verify GET /api/decisions & GET /api/overview expose multi-harness metadata
      const decRes = await reqJson(baseUrl, '/api/decisions?scope=all', { headers: authHeaders });
      assert.equal(decRes.status, 200);
      const instHarnessMap = Object.fromEntries(decRes.json.instances.map((i) => [i.name, i.harness]));
      assert.deepEqual(instHarnessMap, {
        'agy-lead': 'antigravity',
        'claude-lead': 'claude',
        'codex-lead': 'codex',
        'cursor-lead': 'cursor',
      });
      const decHarnessMap = Object.fromEntries(decRes.json.decisions.map((d) => [d.leadName, d.harness]));
      assert.deepEqual(decHarnessMap, {
        'agy-lead': 'antigravity',
        'claude-lead': 'claude',
        'codex-lead': 'codex',
        'cursor-lead': 'cursor',
      });

      const ovRes = await reqJson(baseUrl, '/api/overview?scope=all', { headers: authHeaders });
      assert.equal(ovRes.status, 200);
      const ovHarnessMap = Object.fromEntries(ovRes.json.instances.map((i) => [i.name, i.harness]));
      assert.deepEqual(ovHarnessMap, {
        'agy-lead': 'antigravity',
        'claude-lead': 'claude',
        'codex-lead': 'codex',
        'cursor-lead': 'cursor',
      });

      // 5. POST /api/decide for Antigravity instance -> agentapi delivery
      const agyDecide = await reqJson(baseUrl, '/api/decide', {
        method: 'POST',
        headers: authHeaders,
        body: {
          leadName: 'agy-lead',
          decisionId: 'P1',
          title: '是否发布桌面版？',
          selectedOption: '发布',
          // Spoofed body.harness must be ignored when leadName is present!
          harness: 'cursor',
        },
      });
      assert.equal(agyDecide.status, 200);
      assert.equal(agyDecide.json.ok, true);
      assert.equal(agyDecide.json.harness, 'antigravity');
      assert.equal(agyDecide.json.delivery, 'agentapi');
      assert.equal(agyDecide.json.projectId, 'proj-agy-1');
      const agyAudit = readRecentAuditEvents(devLeadHome, 'agy-lead', { limit: 5 });
      assert.equal(agyAudit[0].type, 'decision_sent');
      assert.equal(agyAudit[0].harness, 'antigravity');
      assert.equal(agyAudit[0].delivery, 'agentapi');

      // 6. POST /api/decide for Claude Code / Codex / Cursor -> 200 + delivery: 'inbox_queued' + inbox.jsonl
      const claudeDecide = await reqJson(baseUrl, '/api/decide', {
        method: 'POST',
        headers: authHeaders,
        body: {
          leadName: 'claude-lead',
          decisionId: 'P1',
          title: '确认缓存策略？',
          selectedOption: '使用 Redis',
          note: '先灰度 10%',
          harness: 'antigravity', // Must be ignored in favor of .owner.json ('claude')
        },
      });
      assert.equal(claudeDecide.status, 200);
      assert.equal(claudeDecide.json.ok, true);
      assert.equal(claudeDecide.json.harness, 'claude');
      assert.equal(claudeDecide.json.delivery, 'inbox_queued');
      assert.equal(claudeDecide.json.message, '[拍板 P1 · 确认缓存策略？] 使用 Redis；补充：先灰度 10%');

      const claudeInboxPath = resolveInboxPath(devLeadHome, 'claude-lead');
      assert.equal(existsSync(claudeInboxPath), true);
      assert.equal(statSync(claudeInboxPath).mode & 0o777, 0o600);
      const claudeAudit = readRecentAuditEvents(devLeadHome, 'claude-lead', { limit: 5 });
      assert.equal(claudeAudit[0].type, 'decision_sent');
      assert.equal(claudeAudit[0].harness, 'claude');
      assert.equal(claudeAudit[0].delivery, 'inbox_queued');

      const codexDecide = await reqJson(baseUrl, '/api/decide', {
        method: 'POST',
        headers: authHeaders,
        body: {
          leadName: 'codex-lead',
          decisionId: 'P1',
          title: '数据库迁移时机？',
          selectedOption: '凌晨低峰',
        },
      });
      assert.equal(codexDecide.status, 200);
      assert.equal(codexDecide.json.harness, 'codex');
      assert.equal(codexDecide.json.delivery, 'inbox_queued');
      assert.equal(existsSync(resolveInboxPath(devLeadHome, 'codex-lead')), true);

      const cursorDecide = await reqJson(baseUrl, '/api/decide', {
        method: 'POST',
        headers: authHeaders,
        body: {
          leadName: 'cursor-lead',
          decisionId: 'P1',
          title: 'UI 组件库升级？',
          selectedOption: '升级 v2',
        },
      });
      assert.equal(cursorDecide.status, 200);
      assert.equal(cursorDecide.json.harness, 'cursor');
      assert.equal(cursorDecide.json.delivery, 'inbox_queued');
      assert.equal(existsSync(resolveInboxPath(devLeadHome, 'cursor-lead')), true);

      // body.harness is allowed as fallback ONLY when leadName is omitted (cursor without leadName -> 400)
      const noLeadCursor = await reqJson(baseUrl, '/api/decide', {
        method: 'POST',
        headers: authHeaders,
        body: {
          conversationId: 'cursor-conv-orphan-01',
          harness: 'cursor',
          message: '[拍板] 缺少 leadName 测试',
        },
      });
      assert.equal(noLeadCursor.status, 400);
      assert.equal(noLeadCursor.json.harness, 'cursor');

      // 7. Cross-language E2E closure: Python Hook drains Node-written inbox.jsonl and injects [拍板 ...],
      //    then a subsequent turn returns {} with zero duplicate delivery!
      const claudeTurn2 = runPythonHook({
        harness: 'claude',
        devLeadHome,
        payload: {
          hook_event_name: 'UserPromptSubmit',
          session_id: 'claude-sess-e2e-001',
          cwd: tmpRoot,
          prompt: '继续推进手头任务',
        },
      });
      assert.equal(claudeTurn2.hookSpecificOutput?.hookEventName, 'UserPromptSubmit');
      const claudeInjected = claudeTurn2.hookSpecificOutput?.additionalContext || '';
      assert.ok(claudeInjected.includes('[dev-lead 面板待执行拍板]'), `unexpected context: ${claudeInjected}`);
      assert.ok(
        claudeInjected.includes('[拍板 P1 · 确认缓存策略？] 使用 Redis；补充：先灰度 10%'),
        `missing decision message in: ${claudeInjected}`,
      );
      assert.equal(readFileSync(claudeInboxPath, 'utf-8').trim(), '', 'inbox.jsonl should be drained after consumption');

      // Second round after consumption MUST NOT re-deliver
      const claudeTurn3 = runPythonHook({
        harness: 'claude',
        devLeadHome,
        payload: {
          hook_event_name: 'UserPromptSubmit',
          session_id: 'claude-sess-e2e-001',
          cwd: tmpRoot,
          prompt: '再查一下最新状态',
        },
      });
      assert.deepEqual(claudeTurn3, {});

      // Verify Codex & Cursor cross-language drain + no-duplicate guarantees too
      const codexTurn2 = runPythonHook({
        harness: 'codex',
        devLeadHome,
        payload: {
          hook_event_name: 'UserPromptSubmit',
          thread_id: 'codex-thread-e2e-001',
          cwd: tmpRoot,
          prompt: '继续',
        },
      });
      assert.ok((codexTurn2.additionalContext || '').includes('[拍板 P1 · 数据库迁移时机？] 凌晨低峰'));
      const codexTurn3 = runPythonHook({
        harness: 'codex',
        devLeadHome,
        payload: {
          hook_event_name: 'UserPromptSubmit',
          thread_id: 'codex-thread-e2e-001',
          cwd: tmpRoot,
          prompt: '下一轮',
        },
      });
      assert.deepEqual(codexTurn3, {});

      const cursorTurn2 = runPythonHook({
        harness: 'cursor',
        devLeadHome,
        payload: {
          hook_event_name: 'beforeSubmitPrompt',
          conversation_id: 'cursor-conv-e2e-001',
          workspace_roots: [tmpRoot],
          prompt: '继续',
        },
      });
      assert.ok((cursorTurn2.additional_context || '').includes('[拍板 P1 · UI 组件库升级？] 升级 v2'));
      const cursorTurn3 = runPythonHook({
        harness: 'cursor',
        devLeadHome,
        payload: {
          hook_event_name: 'beforeSubmitPrompt',
          conversation_id: 'cursor-conv-e2e-001',
          workspace_roots: [tmpRoot],
          prompt: '下一轮',
        },
      });
      assert.deepEqual(cursorTurn3, {});
    } finally {
      if (savedAgentApiExe === undefined) delete process.env.ANTIGRAVITY_AGENTAPI_EXE;
      else process.env.ANTIGRAVITY_AGENTAPI_EXE = savedAgentApiExe;
      started?.shutdown();
      rmSync(tmpRoot, { recursive: true, force: true });
    }
  });
});
