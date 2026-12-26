/**
 * Zero-dependency Node test suite for dev-lead-panel WeCom inbound bridge:
 *   - wecom-bridge-discovery.mjs (0600 atomic write, host-env gating, pid+token safe cleanup)
 *   - agentapi.mjs (positional --as-user args, ANTIGRAVITY_PROJECT_ID deletion for empty/unspecified)
 *   - conversation-service.mjs (Connect HTTP+JSON GetConversation, CSRF redaction, graceful degrade)
 *   - transcript-watcher.mjs (byte-offset tailing, partial UTF-8 line buffering, tool_calls filtering,
 *     RUN_STATE_IDLE coordination, timeout & AbortSignal)
 *   - wecom-reply-format.mjs (cat-latex KaTeX stripping, code protection, link rewriting, UTF-8 byte cap)
 *   - wecom-ipc-client.mjs (loopback enforcement, token redaction, /v1/send/report POST)
 *   - wecom-bridge-handler.mjs + router.mjs + server.mjs (loopback + Bearer timingSafeEqual auth,
 *     token isolation from uiToken, msg_id TTL dedupe, per-conversation serial queue, full E2E loop)
 */

import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import {
  appendFileSync,
  chmodSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  statSync,
  writeFileSync,
} from 'node:fs';
import { createServer, request as httpRequest } from 'node:http';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

import { createWecomBridgeHandler } from '../plugins/dev-lead-panel/sidecars/panel/lib/http/wecom-bridge-handler.mjs';
import {
  execAgentApi,
  resolveProjectIdForConversation,
  sendMessageAsUser,
} from '../plugins/dev-lead-panel/sidecars/panel/lib/infra/agentapi.mjs';
import { getConversationState } from '../plugins/dev-lead-panel/sidecars/panel/lib/infra/conversation-service.mjs';
import {
  createIncrementalJsonlReader,
  getTranscriptOffset,
  resolveTranscriptPath,
  waitForTranscriptReply,
} from '../plugins/dev-lead-panel/sidecars/panel/lib/infra/transcript-watcher.mjs';
import {
  cleanupWecomBridgeDiscovery,
  generateBridgeToken,
  hasAntigravityHostCapability,
  readWecomBridgeDiscovery,
  shouldPublishWecomBridge,
  writeWecomBridgeDiscovery,
} from '../plugins/dev-lead-panel/sidecars/panel/lib/infra/wecom-bridge-discovery.mjs';
import {
  isLoopbackHost,
  loadWecomIpcConfig,
  sendWecomMarkdownReport,
} from '../plugins/dev-lead-panel/sidecars/panel/lib/infra/wecom-ipc-client.mjs';
import {
  formatWecomReply,
  stripDevLeadKatex,
  truncateUtf8Bytes,
  WECOM_MAX_MARKDOWN_BYTES,
} from '../plugins/dev-lead-panel/sidecars/panel/lib/infra/wecom-reply-format.mjs';
import { startServer } from '../plugins/dev-lead-panel/sidecars/panel/server.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = resolve(__dirname, '..');
const CORE_CLI = join(REPO_ROOT, 'core', 'cli.py');
const PY_BIN = process.env.DEV_LEAD_PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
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

function reqJson(baseUrl, path, { method = 'GET', headers = {}, body = null } = {}) {
  return new Promise((resolvePromise, reject) => {
    const url = new URL(path, baseUrl);
    const reqHeaders = { ...headers };
    let payload = null;
    if (body !== null) {
      payload = typeof body === 'string' ? body : JSON.stringify(body);
      if (!reqHeaders['Content-Type']) reqHeaders['Content-Type'] = 'application/json';
      reqHeaders['Content-Length'] = String(Buffer.byteLength(payload));
    }
    const req = httpRequest(
      { hostname: url.hostname, port: url.port, path: `${url.pathname}${url.search}`, method, headers: reqHeaders, agent: false },
      (res) => {
        const chunks = [];
        res.on('data', (c) => chunks.push(c));
        res.on('end', () => {
          const text = Buffer.concat(chunks).toString('utf-8');
          let json = null;
          try { json = JSON.parse(text); } catch { json = null; }
          resolvePromise({ status: res.statusCode, headers: res.headers, text, json });
        });
      },
    );
    req.on('error', reject);
    if (payload !== null) req.write(payload);
    req.end();
  });
}

function listenServer(srv) {
  return new Promise((resolvePromise) => {
    srv.listen(0, '127.0.0.1', () => {
      const addr = srv.address();
      resolvePromise({ port: addr.port, baseUrl: `http://127.0.0.1:${addr.port}` });
    });
  });
}

function closeServer(srv) {
  return new Promise((resolvePromise) => {
    if (!srv?.listening) { resolvePromise(); return; }
    srv.close(() => resolvePromise());
  });
}

describe('wecom-bridge-discovery.mjs — atomic 0600 discovery & pid+token safe cleanup', () => {
  test('host gating requires both LS address and CSRF token unless explicitly overridden', () => {
    assert.equal(hasAntigravityHostCapability({}), false);
    assert.equal(hasAntigravityHostCapability({ ANTIGRAVITY_LS_ADDRESS: '127.0.0.1:9000' }), false);
    assert.equal(hasAntigravityHostCapability({ ANTIGRAVITY_CSRF_TOKEN: 'csrf-1' }), false);
    assert.equal(
      hasAntigravityHostCapability({ ANTIGRAVITY_LS_ADDRESS: '127.0.0.1:9000', ANTIGRAVITY_CSRF_TOKEN: 'csrf-1' }),
      true,
    );
    assert.equal(shouldPublishWecomBridge({ env: {} }), false);
    assert.equal(shouldPublishWecomBridge({ enabled: true, env: {} }), true);
    assert.equal(
      shouldPublishWecomBridge({
        enabled: false,
        env: { ANTIGRAVITY_LS_ADDRESS: '127.0.0.1:9000', ANTIGRAVITY_CSRF_TOKEN: 'csrf-1' },
      }),
      false,
    );
    assert.equal(shouldPublishWecomBridge({ env: { DEV_LEAD_WECOM_BRIDGE: '1' } }), true);
    assert.equal(
      shouldPublishWecomBridge({
        env: { ANTIGRAVITY_LS_ADDRESS: '127.0.0.1:9000', ANTIGRAVITY_CSRF_TOKEN: 'csrf-1', DEV_LEAD_WECOM_BRIDGE: '0' },
      }),
      false,
    );
  });

  test('writes 0600 atomic contract file and only deletes when both pid and token match', () => {
    const tmp = mkdtempSync(join(tmpdir(), 'dev-lead-wb-disc-'));
    try {
      const tok1 = generateBridgeToken();
      assert.equal(tok1.length, 64);

      const { path: filePath, record } = writeWecomBridgeDiscovery(tmp, {
        port: 19001,
        token: tok1,
        pid: 4242,
        updatedAtMs: 1798280000123,
      });

      assert.equal(existsSync(filePath), true);
      assert.deepEqual(readdirSync(tmp), ['wecom-bridge.json']);
      if (process.platform !== 'win32') {
        assert.equal(statSync(filePath).mode & 0o777, 0o600);
      }
      assert.deepEqual(record, {
        url: 'http://127.0.0.1:19001/_sidecar/wecom/inbound',
        token: tok1,
        pid: 4242,
        updated_at_ms: 1798280000123,
      });
      assert.deepEqual(readWecomBridgeDiscovery(filePath), record);

      // Mismatched pid or token must NOT delete the file (protects newly restarted process)
      assert.equal(cleanupWecomBridgeDiscovery(filePath, { pid: 9999, token: tok1 }), false);
      assert.equal(cleanupWecomBridgeDiscovery(filePath, { pid: 4242, token: generateBridgeToken() }), false);
      assert.equal(existsSync(filePath), true);

      // Exact pid + token match deletes cleanly
      assert.equal(cleanupWecomBridgeDiscovery(filePath, { pid: 4242, token: tok1 }), true);
      assert.equal(existsSync(filePath), false);
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }
  });
});

describe('agentapi.mjs — positional --as-user args & ANTIGRAVITY_PROJECT_ID semantics', () => {
  test('deletes inherited ANTIGRAVITY_PROJECT_ID only on explicit empty/null projectId and preserves it when undefined', async () => {
    const tmp = mkdtempSync(join(tmpdir(), 'dev-lead-agentapi-'));
    try {
      const logPath = join(tmp, 'calls.jsonl');
      const mockExe = makeNodeExecutable(
        tmp,
        'mock-agentapi',
        `import { appendFileSync } from 'node:fs';
const args = process.argv.slice(2);
appendFileSync(${JSON.stringify(logPath)}, JSON.stringify({
  args,
  hasProjectId: Object.prototype.hasOwnProperty.call(process.env, 'ANTIGRAVITY_PROJECT_ID'),
  projectId: process.env.ANTIGRAVITY_PROJECT_ID ?? null,
}) + '\\n');
if (args[0] === 'agentapi' && args[1] === 'get-conversation-metadata') {
  const sid = args[2];
  if (sid === 'conv-meta-empty') {
    console.log(JSON.stringify({ response: { conversationMetadata: { metadata: { projectId: '' } } } }));
    process.exit(0);
  }
  if (sid === 'conv-with-proj') {
    console.log(JSON.stringify({ response: { conversationMetadata: { metadata: { projectId: 'proj-target-99' } } } }));
    process.exit(0);
  }
  console.log(JSON.stringify({ error: 'not found' }));
  process.exit(1);
}
if (args[0] === 'agentapi' && args[1] === 'send-message') {
  console.log(JSON.stringify({ response: { delivered: true } }));
  process.exit(0);
}
process.exit(1);
`,
      );

      const pollutedEnv = {
        ...process.env,
        ANTIGRAVITY_AGENTAPI_EXE: mockExe,
        ANTIGRAVITY_PROJECT_ID: 'proj-inherited-workspace',
      };

      // Case 1: target conversation has empty projectId "" -> deletes inherited ANTIGRAVITY_PROJECT_ID
      const resolvedEmpty = await resolveProjectIdForConversation('conv-meta-empty', { env: pollutedEnv });
      assert.equal(resolvedEmpty, '');
      await sendMessageAsUser('conv-meta-empty', '你好大总管', { env: pollutedEnv });

      // Case 2: target conversation has explicit projectId -> sets target projectId
      await sendMessageAsUser('conv-with-proj', '查一下构建', { env: pollutedEnv });

      // Case 3: metadata lookup fails (undefined) without fallbackProjectId -> preserves inherited projectId
      await sendMessageAsUser('conv-unknown-inherit', '保留继承测试', { env: pollutedEnv });

      // Case 4: metadata lookup fails with explicit fallbackProjectId: '' -> deletes inherited projectId
      await sendMessageAsUser('conv-unknown-clear', '跨项目清除测试', { env: pollutedEnv, fallbackProjectId: '' });

      // Case 5: direct execAgentApi with projectId: undefined preserves inherited projectId (/_sidecar/send-message compat)
      await execAgentApi(['send-message', '--as-user', 'conv-direct-inherit', 'inherit'], { env: pollutedEnv });

      // Case 6: direct execAgentApi with projectId: '' or null deletes inherited projectId
      await execAgentApi(['send-message', '--as-user', 'conv-direct-empty', 'empty'], { projectId: '', env: pollutedEnv });
      await execAgentApi(['send-message', '--as-user', 'conv-direct-null', 'null'], { projectId: null, env: pollutedEnv });

      const calls = readFileSync(logPath, 'utf-8').trim().split('\n').map((l) => JSON.parse(l));
      const sendCalls = calls.filter((c) => c.args[1] === 'send-message');
      assert.equal(sendCalls.length, 7);

      assert.deepEqual(sendCalls[0].args, ['agentapi', 'send-message', '--as-user', 'conv-meta-empty', '你好大总管']);
      assert.equal(sendCalls[0].hasProjectId, false);

      assert.deepEqual(sendCalls[1].args, ['agentapi', 'send-message', '--as-user', 'conv-with-proj', '查一下构建']);
      assert.equal(sendCalls[1].hasProjectId, true);
      assert.equal(sendCalls[1].projectId, 'proj-target-99');

      assert.deepEqual(sendCalls[2].args, ['agentapi', 'send-message', '--as-user', 'conv-unknown-inherit', '保留继承测试']);
      assert.equal(sendCalls[2].hasProjectId, true);
      assert.equal(sendCalls[2].projectId, 'proj-inherited-workspace');

      assert.deepEqual(sendCalls[3].args, ['agentapi', 'send-message', '--as-user', 'conv-unknown-clear', '跨项目清除测试']);
      assert.equal(sendCalls[3].hasProjectId, false);

      assert.deepEqual(sendCalls[4].args, ['agentapi', 'send-message', '--as-user', 'conv-direct-inherit', 'inherit']);
      assert.equal(sendCalls[4].hasProjectId, true);
      assert.equal(sendCalls[4].projectId, 'proj-inherited-workspace');

      assert.deepEqual(sendCalls[5].args, ['agentapi', 'send-message', '--as-user', 'conv-direct-empty', 'empty']);
      assert.equal(sendCalls[5].hasProjectId, false);

      assert.deepEqual(sendCalls[6].args, ['agentapi', 'send-message', '--as-user', 'conv-direct-null', 'null']);
      assert.equal(sendCalls[6].hasProjectId, false);
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }
  });
});

describe('conversation-service.mjs & transcript-watcher.mjs — state & incremental extraction', () => {
  test('ConversationService parses runState, sends CSRF header, redacts secret on error, and degrades when unset', async () => {
    const degraded = await getConversationState('conv-1', { env: {} });
    assert.equal(degraded.ok, false);
    assert.equal(degraded.available, false);

    let seenHeaders = null;
    let seenBody = null;
    let mode = 'ok';
    const srv = createServer((req, res) => {
      const chunks = [];
      req.on('data', (c) => chunks.push(c));
      req.on('end', () => {
        seenHeaders = req.headers;
        seenBody = JSON.parse(Buffer.concat(chunks).toString('utf-8'));
        if (mode === 'err') {
          res.writeHead(403, { 'Content-Type': 'text/plain' });
          res.end('denied for token secret-csrf-xyz');
          return;
        }
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ id: seenBody.conversationId, state: { runState: 'RUN_STATE_IDLE', updateTime: '2026-12-26T12:00:00Z' } }));
      });
    });
    const { port } = await listenServer(srv);
    try {
      const ok = await getConversationState('conv-abc', {
        lsAddress: `127.0.0.1:${port}`,
        csrfToken: 'secret-csrf-xyz',
      });
      assert.equal(ok.ok, true);
      assert.equal(ok.available, true);
      assert.equal(ok.runState, 'RUN_STATE_IDLE');
      assert.equal(seenHeaders['connect-protocol-version'], '1');
      assert.equal(seenHeaders['x-antigravity-csrf-token'], 'secret-csrf-xyz');
      assert.deepEqual(seenBody, { conversationId: 'conv-abc' });

      mode = 'err';
      const failed = await getConversationState('conv-abc', {
        lsAddress: `127.0.0.1:${port}`,
        csrfToken: 'secret-csrf-xyz',
      });
      assert.equal(failed.ok, false);
      assert.equal(failed.error.includes('secret-csrf-xyz'), false);
      assert.equal(failed.error.includes('[REDACTED]'), true);
    } finally {
      await closeServer(srv);
    }
  });

  test('incremental JSONL reader handles partial multi-byte UTF-8 lines without corruption', () => {
    const tmp = mkdtempSync(join(tmpdir(), 'dev-lead-jsonl-'));
    try {
      const filePath = join(tmp, 'transcript.jsonl');
      writeFileSync(filePath, JSON.stringify({ type: 'PLANNER_RESPONSE', content: '旧消息' }) + '\n', 'utf-8');
      const offset = getTranscriptOffset(filePath);
      const reader = createIncrementalJsonlReader(filePath, offset);
      assert.deepEqual(reader.readNewEntries(), []);

      // Split a Chinese UTF-8 character across two partial writes
      const fullLine = Buffer.from(JSON.stringify({ type: 'PLANNER_RESPONSE', status: 'DONE', content: '你好世界🐱完成' }) + '\n', 'utf-8');
      const splitAt = fullLine.indexOf(Buffer.from('世界', 'utf-8')) + 1; // cuts right inside '世'
      appendFileSync(filePath, fullLine.subarray(0, splitAt));
      assert.deepEqual(reader.readNewEntries(), []);

      appendFileSync(filePath, fullLine.subarray(splitAt));
      const entries = reader.readNewEntries();
      assert.equal(entries.length, 1);
      assert.equal(entries[0].content, '你好世界🐱完成');
      assert.equal(entries[0].content.includes('\uFFFD'), false);
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }
  });

  test('waitForTranscriptReply skips tool_calls turns, waits for IDLE after activity, and extracts final reply', async () => {
    const tmp = mkdtempSync(join(tmpdir(), 'dev-lead-watch-'));
    try {
      const convId = 'conv-watch-001';
      const transcriptPath = resolveTranscriptPath(convId, { appDataDirs: [tmp] });
      mkdirSync(dirname(transcriptPath), { recursive: true });
      writeFileSync(transcriptPath, JSON.stringify({ type: 'PLANNER_RESPONSE', status: 'DONE', content: '上一轮旧回复' }) + '\n', 'utf-8');
      const startOffset = getTranscriptOffset(transcriptPath);

      let pollCount = 0;
      const getConversationFn = async () => {
        pollCount += 1;
        if (pollCount === 1) {
          // Still idle immediately after injection, no new transcript entries yet
          return { ok: true, available: true, runState: 'RUN_STATE_IDLE' };
        }
        if (pollCount === 2) {
          appendFileSync(
            transcriptPath,
            JSON.stringify({ type: 'USER_INPUT', source: 'USER_EXPLICIT', status: 'DONE', content: '查状态' }) + '\n' +
            JSON.stringify({ type: 'PLANNER_RESPONSE', status: 'DONE', tool_calls: [{ name: 'run_command' }] }) + '\n',
            'utf-8',
          );
          return { ok: true, available: true, runState: 'RUN_STATE_RUNNING' };
        }
        if (pollCount === 3) {
          appendFileSync(
            transcriptPath,
            JSON.stringify({ type: 'GENERIC', source: 'MODEL', content: 'tool result' }) + '\n',
            'utf-8',
          );
          return { ok: true, available: true, runState: 'RUN_STATE_RUNNING' };
        }
        appendFileSync(
          transcriptPath,
          JSON.stringify({ type: 'PLANNER_RESPONSE', status: 'DONE', content: '本轮最终回复：一切正常' }) + '\n',
          'utf-8',
        );
        return { ok: true, available: true, runState: 'RUN_STATE_IDLE' };
      };

      const res = await waitForTranscriptReply({
        transcriptPath,
        conversationId: convId,
        startOffset,
        getConversationFn,
        pollIntervalMs: 25,
        timeoutMs: 3000,
      });

      assert.equal(res.ok, true);
      assert.equal(res.reason, 'idle_with_reply');
      assert.equal(res.reply, '本轮最终回复：一切正常');
      assert.ok(pollCount >= 4);
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }
  });

  test('waitForTranscriptReply supports transcript-only fallback, degrades on GetConversation errors, anchors on USER_INPUT, and respects AbortSignal', async () => {
    const tmp = mkdtempSync(join(tmpdir(), 'dev-lead-watch-fb-'));
    try {
      // 1. ConversationService unavailable -> transcript-only settle (with USER_INPUT)
      const transcriptPath = join(tmp, 'transcript.jsonl');
      setTimeout(() => {
        appendFileSync(
          transcriptPath,
          JSON.stringify({ type: 'USER_INPUT', source: 'USER_EXPLICIT', status: 'DONE', content: 'hi' }) + '\n' +
          JSON.stringify({ type: 'PLANNER_RESPONSE', status: 'DONE', content: '降级提取成功' }) + '\n',
          'utf-8',
        );
      }, 25);

      const fallback = await waitForTranscriptReply({
        transcriptPath,
        conversationId: 'conv-fb',
        startOffset: 0,
        getConversationFn: async () => ({ ok: false, available: false, runState: '' }),
        pollIntervalMs: 20,
        settleMs: 60,
        timeoutMs: 2000,
      });
      assert.equal(fallback.ok, true);
      assert.equal(fallback.reason, 'transcript_settled');
      assert.equal(fallback.reply, '降级提取成功');

      // 2. Host mode GetConversation repeatedly failing (available: true, ok: false) degrades to settle instead of hanging
      const errPath = join(tmp, 'transcript-err.jsonl');
      writeFileSync(
        errPath,
        JSON.stringify({ type: 'USER_INPUT', source: 'USER_EXPLICIT', status: 'DONE', content: '检查状态' }) + '\n' +
        JSON.stringify({ type: 'PLANNER_RESPONSE', status: 'DONE', content: '服务报错降级成功' }) + '\n',
        'utf-8',
      );
      let errPolls = 0;
      const serviceErrRes = await waitForTranscriptReply({
        transcriptPath: errPath,
        conversationId: 'conv-err',
        startOffset: 0,
        getConversationFn: async () => {
          errPolls += 1;
          return { ok: false, available: true, runState: '', error: 'HTTP 503' };
        },
        pollIntervalMs: 20,
        settleMs: 60,
        maxConvErrorsBeforeFallback: 3,
        timeoutMs: 5000,
      });
      assert.equal(serviceErrRes.ok, true);
      assert.equal(serviceErrRes.reason, 'service_error_settled');
      assert.equal(serviceErrRes.reply, '服务报错降级成功');
      assert.ok(errPolls >= 3);

      // 3. Ongoing prior desktop turn race: old PLANNER_RESPONSE -> brief IDLE -> new USER_INPUT -> new PLANNER_RESPONSE
      const racePath = join(tmp, 'transcript-race.jsonl');
      writeFileSync(racePath, '', 'utf-8');
      let racePoll = 0;
      const raceRes = await waitForTranscriptReply({
        transcriptPath: racePath,
        conversationId: 'conv-race',
        startOffset: 0,
        getConversationFn: async () => {
          racePoll += 1;
          if (racePoll === 1) {
            // Prior desktop turn finishes and briefly hits IDLE before our USER_INPUT lands
            appendFileSync(
              racePath,
              JSON.stringify({ type: 'PLANNER_RESPONSE', status: 'DONE', content: '桌面上一轮旧回复-绝不能误抓' }) + '\n',
              'utf-8',
            );
            return { ok: true, available: true, runState: 'RUN_STATE_IDLE' };
          }
          if (racePoll === 2) {
            // Our injected USER_INPUT arrives and session starts running
            appendFileSync(
              racePath,
              JSON.stringify({ type: 'USER_INPUT', source: 'USER_EXPLICIT', status: 'DONE', content: '企微新提问' }) + '\n',
              'utf-8',
            );
            return { ok: true, available: true, runState: 'RUN_STATE_RUNNING' };
          }
          appendFileSync(
            racePath,
            JSON.stringify({ type: 'PLANNER_RESPONSE', status: 'DONE', content: '本轮企微真正新回复' }) + '\n',
            'utf-8',
          );
          return { ok: true, available: true, runState: 'RUN_STATE_IDLE' };
        },
        pollIntervalMs: 20,
        userInputGraceMs: 400,
        timeoutMs: 3000,
      });
      assert.equal(raceRes.ok, true);
      assert.equal(raceRes.reason, 'idle_with_reply');
      assert.equal(raceRes.reply, '本轮企微真正新回复');

      // 4. Extreme fallback when no USER_INPUT entry is ever written still succeeds after userInputGraceMs
      const noInputPath = join(tmp, 'transcript-no-user-input.jsonl');
      writeFileSync(
        noInputPath,
        JSON.stringify({ type: 'PLANNER_RESPONSE', status: 'DONE', content: '无USER_INPUT兜底回复' }) + '\n',
        'utf-8',
      );
      const noInputRes = await waitForTranscriptReply({
        transcriptPath: noInputPath,
        conversationId: 'conv-no-input',
        startOffset: 0,
        getConversationFn: async () => ({ ok: true, available: true, runState: 'RUN_STATE_IDLE' }),
        pollIntervalMs: 20,
        userInputGraceMs: 80,
        timeoutMs: 2000,
      });
      assert.equal(noInputRes.ok, true);
      assert.equal(noInputRes.reason, 'idle_without_user_input_fallback');
      assert.equal(noInputRes.reply, '无USER_INPUT兜底回复');

      // 5. AbortSignal cancels promptly
      const ac = new AbortController();
      setTimeout(() => ac.abort(), 35);
      const aborted = await waitForTranscriptReply({
        transcriptPath,
        conversationId: 'conv-fb',
        startOffset: getTranscriptOffset(transcriptPath),
        getConversationFn: async () => ({ ok: true, available: true, runState: 'RUN_STATE_RUNNING' }),
        pollIntervalMs: 20,
        timeoutMs: 5000,
        signal: ac.signal,
      });
      assert.equal(aborted.ok, false);
      assert.equal(aborted.aborted, true);
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }
  });
});

describe('wecom-reply-format.mjs — KaTeX stripping, link cleanup & UTF-8 4000B boundary', () => {
  test('strips dev-lead cat-latex header and color formulas while preserving code blocks and https links', () => {
    const raw = [
      '$$\\color{#5e5648}{\\text{─}}\\;\\color{#c8b89d}{\\texttt{12-26 15:14}}\\;\\color{#5e5648}{\\text{─}}$$',
      '',
      '> 🐱：$\\color{#c8b89d}{\\text{覆盖率 98\\%，修完 \\#42 和 foo\\_bar}}$',
      '',
      '详情见 [T13-1.md](file:///tmp/T13-1.md)、[面板](sidecar://dev-lead-panel/panel/)、[会话](conversation://abc) 与 [工蜂](https://git.woa.com/a/b)。',
      '',
      '价格 $10 到 $20，行内代码 `$\\color{#fff}{\\text{keep}}$` 不变：',
      '```latex',
      '$$\\color{#ff0000}{\\text{keep fence}}$$',
      '```',
    ].join('\n');

    const cleaned = stripDevLeadKatex(raw);
    assert.equal(cleaned.includes('\\color'), true); // only inside protected code blocks!
    assert.equal(cleaned.startsWith('─ 12-26 15:14 ─'), true);
    assert.equal(cleaned.includes('> 🐱：覆盖率 98%，修完 #42 和 foo_bar'), true);
    assert.equal(cleaned.includes('`T13-1.md`'), true);
    assert.equal(cleaned.includes('`面板`'), true);
    assert.equal(cleaned.includes('`会话`'), true);
    assert.equal(cleaned.includes('[工蜂](https://git.woa.com/a/b)'), true);
    assert.equal(cleaned.includes('价格 $10 到 $20'), true);
    assert.equal(cleaned.includes('`$\\color{#fff}{\\text{keep}}$`'), true);
    assert.equal(cleaned.includes('$$\\color{#ff0000}{\\text{keep fence}}$$'), true);
  });

  test('truncates multi-byte Chinese & emoji text safely within UTF-8 byte limit without corrupting characters', () => {
    const longChinese = '🐱测试中文消息内容'.repeat(300); // > 6000 bytes
    assert.ok(Buffer.byteLength(longChinese, 'utf-8') > WECOM_MAX_MARKDOWN_BYTES);

    const truncated = truncateUtf8Bytes(longChinese, WECOM_MAX_MARKDOWN_BYTES);
    assert.ok(Buffer.byteLength(truncated, 'utf-8') <= WECOM_MAX_MARKDOWN_BYTES);
    assert.equal(truncated.includes('\uFFFD'), false);
    assert.equal(Buffer.from(truncated, 'utf-8').toString('utf-8'), truncated);

    const formatted = formatWecomReply(`\`\`\`js\n${'const 汉字 = "🐱";\n'.repeat(250)}\`\`\``, { maxBytes: 1200 });
    assert.ok(Buffer.byteLength(formatted, 'utf-8') <= 1200);
    assert.equal(formatted.includes('\uFFFD'), false);
    const fenceCount = (formatted.match(/^```/gm) || []).length;
    assert.equal(fenceCount % 2, 0, 'truncated fenced code block should be cleanly closed');
  });
});

describe('wecom-ipc-client.mjs — loopback enforcement & secret redaction', () => {
  test('rejects non-loopback ipc_host and redacts ipc_token on HTTP errors', async () => {
    assert.equal(isLoopbackHost('127.0.0.1'), true);
    assert.equal(isLoopbackHost('localhost'), true);
    assert.equal(isLoopbackHost('::1'), true);
    assert.equal(isLoopbackHost('192.168.1.50'), false);

    const tmp = mkdtempSync(join(tmpdir(), 'dev-lead-ipc-'));
    try {
      const badCfg = join(tmp, 'bad-wecom.json');
      writeFileSync(badCfg, JSON.stringify({ ipc_host: '10.0.0.2', ipc_port: 18791, ipc_token: 'tok-bad' }), 'utf-8');
      assert.throws(() => loadWecomIpcConfig({ configPath: badCfg }), /non-loopback/i);

      let receivedAuth = '';
      let receivedPayload = null;
      let statusMode = 200;
      const mockIpc = createServer((req, res) => {
        const chunks = [];
        req.on('data', (c) => chunks.push(c));
        req.on('end', () => {
          receivedAuth = req.headers.authorization || '';
          receivedPayload = JSON.parse(Buffer.concat(chunks).toString('utf-8'));
          if (statusMode !== 200) {
            res.writeHead(statusMode, { 'Content-Type': 'application/json' });
            res.end(JSON.stringify({ error: 'invalid secret super-secret-ipc-token-999' }));
            return;
          }
          res.writeHead(200, { 'Content-Type': 'application/json' });
          res.end(JSON.stringify({ ok: true, sent: true }));
        });
      });
      const { port } = await listenServer(mockIpc);
      try {
        const goodCfg = join(tmp, 'wecom.json');
        writeFileSync(
          goodCfg,
          JSON.stringify({ ipc_host: '127.0.0.1', ipc_port: port, ipc_token: 'super-secret-ipc-token-999' }),
          'utf-8',
        );

        const ok = await sendWecomMarkdownReport({
          markdown: '测试回推',
          source: 'dev-lead-bridge',
          dedupeKey: 'wecom-bridge:m-1',
          configPath: goodCfg,
        });
        assert.equal(ok.ok, true);
        assert.equal(receivedAuth, 'Bearer super-secret-ipc-token-999');
        assert.deepEqual(receivedPayload, {
          format: 'markdown',
          markdown: '测试回推',
          source: 'dev-lead-bridge',
          dedupe_key: 'wecom-bridge:m-1',
        });

        statusMode = 401;
        await assert.rejects(
          () => sendWecomMarkdownReport({ markdown: '触发错误', configPath: goodCfg }),
          (err) => {
            assert.equal(err.message.includes('super-secret-ipc-token-999'), false);
            assert.equal(err.message.includes('[REDACTED]'), true);
            return true;
          },
        );
      } finally {
        await closeServer(mockIpc);
      }
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }
  });
});

describe('wecom-bridge-handler.mjs — loopback guard, msg_id dedupe & per-conversation serial queue', () => {
  function makeMockReq({ remoteAddress = '127.0.0.1', auth = '', body = {} } = {}) {
    const payload = Buffer.from(JSON.stringify(body), 'utf-8');
    const listeners = {};
    const req = {
      socket: { remoteAddress },
      headers: auth ? { authorization: auth } : {},
      on(ev, fn) {
        listeners[ev] = fn;
        if (ev === 'end') {
          queueMicrotask(() => {
            listeners.data?.(payload);
            listeners.end?.();
          });
        }
      },
      destroy() {},
    };
    return req;
  }

  function makeMockRes() {
    let status = 0;
    let body = '';
    return {
      writeHead(code) { status = code; },
      end(chunk) { body = String(chunk || ''); },
      get result() { return { status, json: body ? JSON.parse(body) : null }; },
    };
  }

  test('rejects non-loopback remoteAddress with 403 and deduplicates msg_id within TTL', async () => {
    let now = 1_000_000;
    const injected = [];
    const pushed = [];
    const handler = createWecomBridgeHandler({
      bridgeToken: 'bridge-tok-123',
      dedupeTtlMs: 5_000,
      nowFn: () => now,
      kernelClient: {
        listInstances: async () => ({
          ok: true,
          instances: [{ name: '大总管', role: 'meta', owner_session: 'conv-meta-001' }],
        }),
      },
      resolveTranscriptPathFn: () => '/tmp/unused.jsonl',
      getTranscriptOffsetFn: () => 0,
      sendMessageAsUserFn: async (sid, text) => { injected.push({ sid, text }); },
      waitForTranscriptReplyFn: async () => ({ ok: true, reply: '收到' }),
      sendReportFn: async (payload) => { pushed.push(payload); },
    });

    // Non-loopback -> 403
    const res403 = makeMockRes();
    await handler.handleInbound(
      makeMockReq({ remoteAddress: '10.0.0.8', auth: 'Bearer bridge-tok-123', body: { text: 'hi' } }),
      res403,
    );
    assert.equal(res403.result.status, 403);

    // First msg-1 -> 202 deduped: false
    const res1 = makeMockRes();
    await handler.handleInbound(
      makeMockReq({ auth: 'Bearer bridge-tok-123', body: { msg_id: 'msg-1', text: '第一次' } }),
      res1,
    );
    assert.equal(res1.result.status, 202);
    assert.equal(res1.result.json.deduped, false);

    // Duplicate msg-1 within TTL -> 202 deduped: true
    const res2 = makeMockRes();
    await handler.handleInbound(
      makeMockReq({ auth: 'Bearer bridge-tok-123', body: { msg_id: 'msg-1', text: '第一次' } }),
      res2,
    );
    assert.equal(res2.result.status, 202);
    assert.equal(res2.result.json.deduped, true);

    await handler.waitForIdle();
    assert.equal(injected.length, 1);
    assert.equal(pushed.length, 1);

    // After TTL expires, msg-1 is accepted again
    now += 6_000;
    const res3 = makeMockRes();
    await handler.handleInbound(
      makeMockReq({ auth: 'Bearer bridge-tok-123', body: { msg_id: 'msg-1', text: 'TTL过期重试' } }),
      res3,
    );
    assert.equal(res3.result.status, 202);
    assert.equal(res3.result.json.deduped, false);
    await handler.waitForIdle();
    assert.equal(injected.length, 2);
  });

  test('serializes concurrent messages to the same conversation so offsets and replies never interleave', async () => {
    const events = [];
    let currentOffset = 0;
    let releaseFirst;
    const firstTurnGate = new Promise((r) => { releaseFirst = r; });

    const handler = createWecomBridgeHandler({
      bridgeToken: 'bridge-serial-tok',
      kernelClient: {
        listInstances: async () => ({
          ok: true,
          instances: [{ name: '大总管', role: 'meta', owner_session: 'conv-serial-01' }],
        }),
      },
      resolveTranscriptPathFn: () => '/tmp/serial.jsonl',
      getTranscriptOffsetFn: () => currentOffset,
      sendMessageAsUserFn: async (_sid, text) => {
        events.push(`inject:${text}@${currentOffset}`);
      },
      waitForTranscriptReplyFn: async ({ startOffset }) => {
        events.push(`watch_start@${startOffset}`);
        if (startOffset === 0) {
          await firstTurnGate;
          currentOffset = 100;
          events.push('watch_done@0');
          return { ok: true, reply: '第一条回复' };
        }
        currentOffset = 200;
        events.push(`watch_done@${startOffset}`);
        return { ok: true, reply: '第二条回复' };
      },
      sendReportFn: async ({ markdown }) => {
        events.push(`push:${markdown}`);
      },
    });

    const r1 = makeMockRes();
    const r2 = makeMockRes();
    await handler.handleInbound(makeMockReq({ auth: 'Bearer bridge-serial-tok', body: { msg_id: 's-1', text: '消息1' } }), r1);
    await handler.handleInbound(makeMockReq({ auth: 'Bearer bridge-serial-tok', body: { msg_id: 's-2', text: '消息2' } }), r2);
    assert.equal(r1.result.status, 202);
    assert.equal(r2.result.status, 202);
    assert.equal(handler.hasActiveJobs(), true);

    releaseFirst();
    await handler.waitForIdle();
    assert.equal(handler.hasActiveJobs(), false);

    assert.deepEqual(events, [
      'inject:消息1@0',
      'watch_start@0',
      'watch_done@0',
      'push:第一条回复',
      'inject:消息2@100',
      'watch_start@100',
      'watch_done@100',
      'push:第二条回复',
    ]);
  });

  test('pushes timeout notice, redacts CSRF token on inject errors, and resolves DEV_LEAD_WECOM_TARGET_LEAD / latest meta lead', async () => {
    const pushed = [];
    const logged = [];
    const csrfSecret = 'csrf-ultra-secret-888';

    // 1. Timeout notice & inject failure redaction with multiple meta leads (picks newest owner_updated_at_ms)
    let mode = 'timeout';
    const handler = createWecomBridgeHandler({
      bridgeToken: 'bridge-err-tok',
      env: { ANTIGRAVITY_CSRF_TOKEN: csrfSecret },
      watchTimeoutMs: 5_000,
      kernelClient: {
        listInstances: async () => ({
          ok: true,
          instances: [
            { name: 'meta-old', role: 'meta', owner_session: 'conv-meta-old', owner_updated_at_ms: 1000 },
            { name: 'meta-new', role: 'meta', owner_session: 'conv-meta-new', owner_updated_at_ms: 5000 },
          ],
        }),
      },
      resolveTranscriptPathFn: () => '/tmp/unused.jsonl',
      getTranscriptOffsetFn: () => 0,
      sendMessageAsUserFn: async (_sid, _text, opts) => {
        assert.equal(opts.fallbackProjectId, '');
        if (mode === 'inject_error') {
          throw new Error(`LS rejected x-antigravity-csrf-token=${csrfSecret}`);
        }
      },
      waitForTranscriptReplyFn: async () => ({ ok: false, timedOut: true, reply: '' }),
      sendReportFn: async (payload) => { pushed.push(payload); },
      onLogError: (msg) => { logged.push(msg); },
    });

    const rTimeout = makeMockRes();
    await handler.handleInbound(makeMockReq({ auth: 'Bearer bridge-err-tok', body: { msg_id: 't-1', text: '慢任务' } }), rTimeout);
    assert.equal(rTimeout.result.status, 202);
    assert.equal(rTimeout.result.json.lead, 'meta-new');
    assert.equal(rTimeout.result.json.conversationId, 'conv-meta-new');
    await handler.waitForIdle();
    assert.equal(pushed.length, 1);
    assert.equal(pushed[0].dedupeKey, 'wecom-bridge:t-1:timeout');
    assert.equal(pushed[0].markdown.includes('仍在处理中'), true);

    mode = 'inject_error';
    const rErr = makeMockRes();
    await handler.handleInbound(makeMockReq({ auth: 'Bearer bridge-err-tok', body: { msg_id: 'e-1', text: '失败任务' } }), rErr);
    assert.equal(rErr.result.status, 202);
    await handler.waitForIdle();
    assert.equal(pushed.length, 2);
    assert.equal(pushed[1].dedupeKey, 'wecom-bridge:e-1:err');
    assert.equal(pushed[1].markdown.includes(csrfSecret), false);
    assert.equal(pushed[1].markdown.includes('[REDACTED]'), true);
    assert.equal(logged.some((m) => m.includes(csrfSecret)), false);

    // 2. DEV_LEAD_WECOM_TARGET_LEAD env override routes to specified lead via getOwner
    const envHandler = createWecomBridgeHandler({
      bridgeToken: 'bridge-env-tok',
      env: { DEV_LEAD_WECOM_TARGET_LEAD: 'custom-lead' },
      kernelClient: {
        getOwner: async (name) =>
          name === 'custom-lead' ? { leadName: 'custom-lead', conversationId: 'conv-custom-77' } : null,
      },
      resolveTranscriptPathFn: () => '/tmp/unused.jsonl',
      getTranscriptOffsetFn: () => 0,
      sendMessageAsUserFn: async () => {},
      waitForTranscriptReplyFn: async () => ({ ok: true, reply: 'ok' }),
      sendReportFn: async () => {},
    });
    const rEnv = makeMockRes();
    await envHandler.handleInbound(makeMockReq({ auth: 'Bearer bridge-env-tok', body: { msg_id: 'env-1', text: '走env路由' } }), rEnv);
    assert.equal(rEnv.result.status, 202);
    assert.equal(rEnv.result.json.lead, 'custom-lead');
    assert.equal(rEnv.result.json.conversationId, 'conv-custom-77');
    await envHandler.waitForIdle();
  });
});

describe('Full E2E — startServer + SQLite + discovery + auth isolation + mock agentapi/LS/wb-wecom', () => {
  test('standalone mode does NOT write wecom-bridge.json and returns 503 on inbound endpoint', async () => {
    const home = mkdtempSync(join(tmpdir(), 'dev-lead-standalone-'));
    const started = startServer({
      devLeadHome: home,
      port: 0,
      uiToken: 'ui-tok-standalone',
      env: {},
      enableAutoUpdate: false,
      registerSignals: false,
      exitOnShutdown: false,
    });
    try {
      await new Promise((r) => started.server.once('listening', r));
      const { port } = started.server.address();
      assert.equal(existsSync(join(home, 'wecom-bridge.json')), false);

      const resp = await reqJson(`http://127.0.0.1:${port}`, '/_sidecar/wecom/inbound', {
        method: 'POST',
        headers: { Authorization: 'Bearer ui-tok-standalone' },
        body: { text: 'hello' },
      });
      assert.equal(resp.status, 503);
    } finally {
      started.shutdown();
      await closeServer(started.server);
      rmSync(home, { recursive: true, force: true });
    }
  });

  test('host mode publishes discovery, enforces token isolation, injects via agentapi, tails transcript, strips KaTeX, and pushes to mock wb-wecom', async () => {
    const tmp = mkdtempSync(join(tmpdir(), 'dev-lead-e2e-wecom-'));
    const devLeadHome = join(tmp, 'home');
    const appDataDir = join(tmp, 'appdata');
    const convId = 'ad104c43-07de-420a-8306-ceaf92afd835';
    const transcriptPath = join(appDataDir, 'brain', convId, '.system_generated', 'logs', 'transcript.jsonl');
    mkdirSync(dirname(transcriptPath), { recursive: true });
    writeFileSync(
      transcriptPath,
      JSON.stringify({ type: 'PLANNER_RESPONSE', status: 'DONE', content: '历史旧内容不应被回推' }) + '\n',
      'utf-8',
    );

    // Seed SQLite meta lead `大总管`
    runCoreCli(devLeadHome, ['instance', 'upsert', '--name=大总管', '--role=meta']);
    runCoreCli(devLeadHome, ['instance', 'claim-owner', '--name=大总管', `--session-id=${convId}`, '--harness=antigravity']);

    // Mock ConversationService HTTP server
    let lsRunState = 'RUN_STATE_IDLE';
    const mockLs = createServer((req, res) => {
      const chunks = [];
      req.on('data', (c) => chunks.push(c));
      req.on('end', () => {
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ id: convId, state: { runState: lsRunState, updateTime: new Date().toISOString() } }));
      });
    });
    const { port: lsPort } = await listenServer(mockLs);

    // Mock wb-wecom IPC server
    const ipcReports = [];
    const mockIpcToken = 'mock-wecom-ipc-secret-token';
    const mockIpc = createServer((req, res) => {
      const chunks = [];
      req.on('data', (c) => chunks.push(c));
      req.on('end', () => {
        ipcReports.push({
          path: req.url,
          auth: req.headers.authorization || '',
          body: JSON.parse(Buffer.concat(chunks).toString('utf-8')),
        });
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ ok: true }));
      });
    });
    const { port: ipcPort } = await listenServer(mockIpc);

    const wecomCfgDir = join(tmp, 'wecom-cfg');
    mkdirSync(wecomCfgDir, { recursive: true });
    writeFileSync(
      join(wecomCfgDir, 'wecom.json'),
      JSON.stringify({ ipc_host: '127.0.0.1', ipc_port: ipcPort, ipc_token: mockIpcToken }),
      'utf-8',
    );

    // Mock agentapi executable that records env/args and appends transcript turns
    const agentApiLog = join(tmp, 'agentapi.jsonl');
    const mockAgentApi = makeNodeExecutable(
      tmp,
      'mock-ls-agentapi',
      `import { appendFileSync } from 'node:fs';
const args = process.argv.slice(2);
appendFileSync(${JSON.stringify(agentApiLog)}, JSON.stringify({
  args,
  hasProjectId: Object.prototype.hasOwnProperty.call(process.env, 'ANTIGRAVITY_PROJECT_ID'),
}) + '\\n');
if (args[0] === 'agentapi' && args[1] === 'get-conversation-metadata') {
  console.log(JSON.stringify({ response: { conversationMetadata: { metadata: { projectId: '' } } } }));
  process.exit(0);
}
if (args[0] === 'agentapi' && args[1] === 'send-message') {
  const replyText = [
    '$$\\\\color{#5e5648}{\\\\text{─}}\\\\;\\\\color{#c8b89d}{\\\\texttt{12-26 18:30}}\\\\;\\\\color{#5e5648}{\\\\text{─}}$$',
    '',
    '> 🐱：$\\\\color{#c8b89d}{\\\\text{收到企微消息，已核对 100\\\\% 通过}}$',
    '',
    '所有服务状态正常，详情见 [报告](file:///tmp/r.md)。',
  ].join('\\n');
  appendFileSync(${JSON.stringify(transcriptPath)}, JSON.stringify({ type: 'USER_INPUT', source: 'USER_EXPLICIT', status: 'DONE', content: args[4] }) + '\\n');
  appendFileSync(${JSON.stringify(transcriptPath)}, JSON.stringify({ type: 'PLANNER_RESPONSE', status: 'DONE', tool_calls: [{ name: 'status' }] }) + '\\n');
  appendFileSync(${JSON.stringify(transcriptPath)}, JSON.stringify({ type: 'PLANNER_RESPONSE', status: 'DONE', content: replyText }) + '\\n');
  console.log(JSON.stringify({ response: { delivered: true } }));
  process.exit(0);
}
process.exit(1);
`,
    );

    const uiToken = 'ui-token-isolated';
    const env = {
      ...PY_ENV,
      ANTIGRAVITY_LS_ADDRESS: `127.0.0.1:${lsPort}`,
      ANTIGRAVITY_CSRF_TOKEN: 'host-csrf-token',
      ANTIGRAVITY_AGENTAPI_EXE: mockAgentApi,
      ANTIGRAVITY_PROJECT_ID: 'proj-stale-window',
      WB_WECOM_CONFIG_DIR: wecomCfgDir,
    };

    const started = startServer({
      devLeadHome,
      port: 0,
      uiToken,
      env,
      enableAutoUpdate: false,
      registerSignals: false,
      exitOnShutdown: false,
      wecomBridgeOptions: {
        appDataDirs: [appDataDir],
        pollIntervalMs: 25,
        watchTimeoutMs: 5_000,
      },
    });

    try {
      await new Promise((r) => started.server.once('listening', r));
      const { port } = started.server.address();
      const baseUrl = `http://127.0.0.1:${port}`;

      // 1. Discovery file exists with 0600 and matches contract
      const discPath = join(devLeadHome, 'wecom-bridge.json');
      const disc = readWecomBridgeDiscovery(discPath);
      assert.ok(disc);
      assert.equal(disc.url, `${baseUrl}/_sidecar/wecom/inbound`);
      assert.equal(disc.pid, process.pid);
      assert.ok(disc.token && disc.token !== uiToken);
      if (process.platform !== 'win32') {
        assert.equal(statSync(discPath).mode & 0o777, 0o600);
      }

      // 2. Strict token isolation: uiToken cannot call wecom inbound; bridgeToken cannot call /api/overview
      const badWithUiTok = await reqJson(baseUrl, '/_sidecar/wecom/inbound', {
        method: 'POST',
        headers: { Authorization: `Bearer ${uiToken}`, 'X-Sidecar-Token': uiToken },
        body: { msg_id: 'e2e-bad', text: 'nope' },
      });
      assert.equal(badWithUiTok.status, 401);

      const badApiWithBridgeTok = await reqJson(baseUrl, '/api/overview', {
        headers: { Authorization: `Bearer ${disc.token}`, 'X-Sidecar-Token': disc.token },
      });
      assert.equal(badApiWithBridgeTok.status, 401);

      // 3. Valid inbound request -> 202 Accepted -> inject -> tail -> strip KaTeX -> push to wb-wecom
      const accepted = await reqJson(baseUrl, '/_sidecar/wecom/inbound', {
        method: 'POST',
        headers: { Authorization: `Bearer ${disc.token}` },
        body: {
          msg_id: 'wx-msg-9001',
          from_userid: 'T49500020A',
          text: '大总管现在进展如何？',
          timestamp_ms: Date.now(),
          source: 'wecom',
        },
      });
      assert.equal(accepted.status, 202);
      assert.equal(accepted.json.ok, true);
      assert.equal(accepted.json.accepted, true);
      assert.equal(accepted.json.deduped, false);
      assert.equal(accepted.json.lead, '大总管');
      assert.equal(accepted.json.conversationId, convId);

      await started.wecomBridge.waitForIdle();

      // Verify agentapi call arguments and cleared ANTIGRAVITY_PROJECT_ID
      const apiCalls = readFileSync(agentApiLog, 'utf-8').trim().split('\n').map((l) => JSON.parse(l));
      const sendCall = apiCalls.find((c) => c.args[1] === 'send-message');
      assert.ok(sendCall);
      assert.deepEqual(sendCall.args, ['agentapi', 'send-message', '--as-user', convId, '大总管现在进展如何？']);
      assert.equal(sendCall.hasProjectId, false);

      // Verify wb-wecom IPC received cleaned Markdown report
      assert.equal(ipcReports.length, 1);
      assert.equal(ipcReports[0].path, '/v1/send/report');
      assert.equal(ipcReports[0].auth, `Bearer ${mockIpcToken}`);
      assert.equal(ipcReports[0].body.format, 'markdown');
      assert.equal(ipcReports[0].body.dedupe_key, 'wecom-bridge:wx-msg-9001');
      assert.equal(ipcReports[0].body.markdown.includes('\\color'), false);
      assert.equal(ipcReports[0].body.markdown.includes('─ 12-26 18:30 ─'), true);
      assert.equal(ipcReports[0].body.markdown.includes('> 🐱：收到企微消息，已核对 100% 通过'), true);
      assert.equal(ipcReports[0].body.markdown.includes('`报告`'), true);
      assert.equal(ipcReports[0].body.markdown.includes('历史旧内容'), false);

      // 4. Shutdown cleans up wecom-bridge.json
      started.shutdown();
      await closeServer(started.server);
      assert.equal(existsSync(discPath), false);
    } finally {
      started.shutdown();
      await closeServer(started.server);
      await closeServer(mockLs);
      await closeServer(mockIpc);
      rmSync(tmp, { recursive: true, force: true });
    }
  });
});
