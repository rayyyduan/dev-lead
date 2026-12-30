/**
 * Zero-dependency Node test suite for Antigravity HostDriver & Panel Sidecar thin probe:
 *   - lib/host/agentapi.mjs (positional --as-user args, ANTIGRAVITY_PROJECT_ID semantics)
 *   - lib/host/conversation-service.mjs (Connect HTTP+JSON GetConversation, CSRF redaction)
 *   - lib/host/runtime-client.mjs & lib/host/driver.mjs (mock UDS dev-lead-runtime.sock
 *     reverse registration, runtime.sessions, heartbeat, exponential-backoff reconnect,
 *     runtime.invoke -> agentapi, runtime.inspect -> ConversationService, <=1 MiB frame bound,
 *     strict zero-credential leakage in every UDS frame & error)
 *   - server.mjs & router.mjs (standalone mode never connects to UDS; host mode connects &
 *     disconnects gracefully; legacy POST /_sidecar/wecom/inbound & wecom-bridge.json removed)
 */

import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import {
  chmodSync,
  existsSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from 'node:fs';
import { createServer as createHttpServer, request as httpRequest } from 'node:http';
import { createServer as createNetServer } from 'node:net';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = resolve(__dirname, '..');
const CORE_CLI = join(REPO_ROOT, 'runtime', 'cli.py');
const PY_BIN = process.env.DEV_LEAD_PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
const PY_ENV = { ...process.env, PYTHONUTF8: '1', PYTHONIOENCODING: 'utf-8', DEV_LEAD_DISABLE_ASYNC_PUMP: '1' };

function runCoreCli(devLeadHome, args) {
  return JSON.parse(
    execFileSync(PY_BIN, [CORE_CLI, `--home=${devLeadHome}`, ...args], { encoding: 'utf-8', env: PY_ENV, timeout: 5_000 }),
  );
}

import {
  execAgentApi,
  resolveProjectIdForConversation,
  sendMessageAsUser,
} from '../plugins/dev-lead-panel/sidecars/panel/lib/host/agentapi.mjs';
import { getConversationState } from '../plugins/dev-lead-panel/sidecars/panel/lib/host/conversation-service.mjs';
import {
  createAntigravityHostDriver,
  hasAntigravityHostEnv,
  normalizeRunState,
  shouldStartHostDriver,
} from '../plugins/dev-lead-panel/sidecars/panel/lib/host/driver.mjs';
import {
  createRuntimeClient,
  getRuntimeSocketPath,
} from '../plugins/dev-lead-panel/sidecars/panel/lib/host/runtime-client.mjs';
import { startServer } from '../plugins/dev-lead-panel/sidecars/panel/server.mjs';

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

function listenHttpServer(srv) {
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

async function waitFor(predicate, timeoutMs = 4_000, intervalMs = 15) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const val = predicate();
    if (val) return val;
    await new Promise((r) => setTimeout(r, intervalMs));
  }
  throw new Error(`waitFor timed out after ${timeoutMs}ms`);
}

function createMockRuntimeCenter(socketPath, { heartbeatIntervalMs = 80, leaseTtlMs = 5_000 } = {}) {
  const frames = [];
  const rawLines = [];
  const sockets = new Set();
  let epochSeq = 0;
  let lastSocket = null;
  let rejectHeartbeatOnce = false;

  const server = createNetServer((sock) => {
    sockets.add(sock);
    lastSocket = sock;
    let buf = Buffer.alloc(0);

    sock.on('data', (chunk) => {
      buf = buf.length > 0 ? Buffer.concat([buf, chunk]) : chunk;
      let nl = buf.indexOf(0x0a);
      while (nl !== -1) {
        const line = buf.subarray(0, nl).toString('utf-8').trim();
        buf = buf.subarray(nl + 1);
        if (line) {
          rawLines.push(line);
          const msg = JSON.parse(line);
          frames.push(msg);
          if (msg.op === 'runtime.register') {
            epochSeq += 1;
            const ack = {
              v: 1,
              ok: true,
              op: 'runtime.register.ack',
              requestId: msg.requestId,
              runtimeId: `rt-agy-${epochSeq}`,
              runtimeEpoch: epochSeq,
              heartbeatIntervalMs,
              leaseTtlMs,
            };
            sock.write(`${JSON.stringify(ack)}\n`);
          } else if (msg.op === 'runtime.heartbeat') {
            if (rejectHeartbeatOnce) {
              rejectHeartbeatOnce = false;
              sock.write(`${JSON.stringify({ v: 1, ok: false, op: 'runtime.heartbeat.ack', error: 'stale epoch' })}\n`);
            } else {
              sock.write(`${JSON.stringify({ v: 1, ok: true, op: 'runtime.heartbeat.ack' })}\n`);
            }
          }
        }
        nl = buf.indexOf(0x0a);
      }
    });

    sock.on('close', () => sockets.delete(sock));
  });

  return {
    server,
    frames,
    rawLines,
    sockets,
    start: () =>
      new Promise((resolve, reject) => {
        if (existsSync(socketPath)) rmSync(socketPath, { force: true });
        server.once('error', reject);
        server.listen(socketPath, () => resolve());
      }),
    send: (frame) => {
      if (!lastSocket || lastSocket.destroyed) throw new Error('No active runtime client socket');
      lastSocket.write(`${JSON.stringify(frame)}\n`);
    },
    dropConnections: () => {
      for (const s of sockets) s.destroy();
    },
    setRejectHeartbeatOnce: (v) => { rejectHeartbeatOnce = Boolean(v); },
    close: async () => {
      for (const s of sockets) s.destroy();
      await closeServer(server);
      if (existsSync(socketPath)) rmSync(socketPath, { force: true });
    },
  };
}

describe('lib/host/agentapi.mjs — positional --as-user args & ANTIGRAVITY_PROJECT_ID semantics', () => {
  test('deletes inherited ANTIGRAVITY_PROJECT_ID on explicit empty/null and preserves it when undefined', async () => {
    const tmp = mkdtempSync(join(tmpdir(), 'dev-lead-host-agentapi-'));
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

      assert.equal(await resolveProjectIdForConversation('conv-meta-empty', { env: pollutedEnv }), '');
      await sendMessageAsUser('conv-meta-empty', '你好大总管', { env: pollutedEnv });
      await sendMessageAsUser('conv-with-proj', '查询状态', { env: pollutedEnv });
      await sendMessageAsUser('conv-explicit-empty', '显式空项目', { projectId: '', env: pollutedEnv });
      await sendMessageAsUser('conv-explicit-null', '显式空对象', { projectId: null, env: pollutedEnv });
      await execAgentApi(['send-message', '--as-user', 'conv-inherit', '保留继承'], { env: pollutedEnv });

      const calls = readFileSync(logPath, 'utf-8').trim().split('\n').map((l) => JSON.parse(l));
      const sends = calls.filter((c) => c.args[1] === 'send-message');
      assert.equal(sends.length, 5);
      assert.deepEqual(sends[0].args, ['agentapi', 'send-message', '--as-user', 'conv-meta-empty', '你好大总管']);
      assert.equal(sends[0].hasProjectId, false);
      assert.deepEqual(sends[1].args, ['agentapi', 'send-message', '--as-user', 'conv-with-proj', '查询状态']);
      assert.equal(sends[1].projectId, 'proj-target-99');
      assert.equal(sends[2].hasProjectId, false);
      assert.equal(sends[3].hasProjectId, false);
      assert.equal(sends[4].hasProjectId, true);
      assert.equal(sends[4].projectId, 'proj-inherited-workspace');
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }
  });
});

describe('lib/host/conversation-service.mjs — Connect GetConversation & CSRF redaction', () => {
  test('queries Connect endpoint, redacts CSRF on error, and degrades cleanly without env', async () => {
    const missing = await getConversationState('conv-1', { env: {} });
    assert.equal(missing.ok, false);
    assert.equal(missing.available, false);

    const secretCsrf = 'csrf-secret-xyz-99999';
    let failNext = false;
    const srv = createHttpServer((req, res) => {
      const chunks = [];
      req.on('data', (c) => chunks.push(c));
      req.on('end', () => {
        assert.equal(req.url, '/product.v1.ConversationService/GetConversation');
        assert.equal(req.headers['connect-protocol-version'], '1');
        assert.equal(req.headers['x-antigravity-csrf-token'], secretCsrf);
        if (failNext) {
          res.writeHead(403, { 'Content-Type': 'text/plain' });
          res.end(`forbidden token=${secretCsrf}`);
          return;
        }
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ state: { runState: 'RUN_STATE_IDLE', updateTime: '2026-12-26T14:00:00Z' } }));
      });
    });
    const { baseUrl } = await listenHttpServer(srv);
    try {
      const ok = await getConversationState('conv-1', { lsAddress: baseUrl, csrfToken: secretCsrf });
      assert.equal(ok.ok, true);
      assert.equal(ok.runState, 'RUN_STATE_IDLE');

      failNext = true;
      const err = await getConversationState('conv-1', { lsAddress: baseUrl, csrfToken: secretCsrf });
      assert.equal(err.ok, false);
      assert.equal(err.statusCode, 403);
      assert.ok(!err.error.includes(secretCsrf), 'CSRF token must be redacted from errors');
      assert.ok(err.error.includes('[REDACTED]'));
    } finally {
      await closeServer(srv);
    }
  });
});

describe('lib/host/driver.mjs & runtime-client.mjs — UDS protocol, heartbeat, reconnect & zero credential leakage', () => {
  test('host env gating and runState normalization', () => {
    assert.equal(hasAntigravityHostEnv({}), false);
    assert.equal(hasAntigravityHostEnv({ ANTIGRAVITY_LS_ADDRESS: '127.0.0.1:9999' }), false);
    assert.equal(hasAntigravityHostEnv({ ANTIGRAVITY_CSRF_TOKEN: 'csrf-1' }), false);
    assert.equal(hasAntigravityHostEnv({ ANTIGRAVITY_LS_ADDRESS: '127.0.0.1:9999', ANTIGRAVITY_CSRF_TOKEN: 'csrf-1' }), true);
    assert.equal(shouldStartHostDriver({ env: {} }), false);
    assert.equal(shouldStartHostDriver({ env: { ANTIGRAVITY_LS_ADDRESS: '127.0.0.1:9999', ANTIGRAVITY_CSRF_TOKEN: 'csrf-1', DEV_LEAD_HOST_DRIVER: '0' } }), false);
    assert.equal(normalizeRunState('RUN_STATE_IDLE'), 'idle');
    assert.equal(normalizeRunState('RUN_STATE_RUNNING'), 'running');
    assert.equal(normalizeRunState('RUN_STATE_WAITING'), 'waiting');
    assert.equal(normalizeRunState(''), 'unknown');
  });

  test('full UDS lifecycle: register, sessions, heartbeat, invoke, inspect, reconnect & zero secret leakage', {
    skip: process.platform === 'win32' ? 'Unix domain sockets run on POSIX' : false,
  }, async () => {
    const tmp = mkdtempSync(join(tmpdir(), 'dl-hd-'));
    const sockPath = getRuntimeSocketPath(tmp);
    const secretCsrf = 'ANTIGRAVITY_SUPER_SECRET_CSRF_TOKEN_9911';
    const invokeCalls = [];
    let currentRunState = 'RUN_STATE_IDLE';
    let lsFailWithSecret = false;

    const lsSrv = createHttpServer((req, res) => {
      const chunks = [];
      req.on('data', (c) => chunks.push(c));
      req.on('end', () => {
        if (lsFailWithSecret) {
          res.writeHead(500, { 'Content-Type': 'text/plain' });
          res.end(`ls failure csrf=${secretCsrf} addr=${lsUrl}`);
          return;
        }
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ state: { runState: currentRunState } }));
      });
    });
    const { baseUrl: lsUrl } = await listenHttpServer(lsSrv);
    const center = createMockRuntimeCenter(sockPath, { heartbeatIntervalMs: 60 });
    await center.start();

    const errors = [];
    const hostEnv = {
      ANTIGRAVITY_LS_ADDRESS: lsUrl,
      ANTIGRAVITY_CSRF_TOKEN: secretCsrf,
      ANTIGRAVITY_PROJECT_ID: 'proj-dev-lead',
      ANTIGRAVITY_CONVERSATION_ID: 'conv-core-01',
      ANTIGRAVITY_WINDOW_ID: 'win-test-01',
    };

    const driver = createAntigravityHostDriver({
      devLeadHome: tmp,
      env: hostEnv,
      bootId: 'boot-test-01',
      heartbeatIntervalMs: 60,
      sessionSyncIntervalMs: 0,
      reconnectInitialMs: 30,
      reconnectMaxMs: 120,
      sendMessageAsUserFn: async (sessionId, prompt, opts) => {
        invokeCalls.push({ sessionId, prompt, projectId: opts.projectId, timeoutMs: opts.timeoutMs });
        if (prompt === '__TRIGGER_ERROR__') {
          throw new Error(`boom csrf=${secretCsrf} ls=${lsUrl}`);
        }
        return { projectId: typeof opts.projectId === 'string' ? opts.projectId : 'proj-dev-lead', result: { delivered: true } };
      },
      resolveProjectIdFn: async (sid) => (sid === 'conv-meta-01' ? '' : 'proj-dev-lead'),
      onError: (err) => errors.push(err.message),
    });

    try {
      driver.start();

      // 1. Register + initial runtime.sessions
      const regFrame = await waitFor(() => center.frames.find((f) => f.op === 'runtime.register'));
      assert.equal(regFrame.v, 1);
      assert.equal(regFrame.runtime.harness, 'antigravity');
      assert.equal(regFrame.runtime.bootId, 'boot-test-01');
      assert.equal(regFrame.runtime.windowId, 'win-test-01');
      assert.equal(regFrame.runtime.pid, process.pid);
      assert.deepEqual(regFrame.runtime.projectIds, ['proj-dev-lead']);
      assert.deepEqual(regFrame.runtime.capabilities, ['session.inspect', 'session.inject', 'reply.explicit']);
      assert.equal(regFrame.runtime.maxConcurrency, 4);

      const sessionsFrame = await waitFor(() => center.frames.find((f) => f.op === 'runtime.sessions'));
      assert.equal(sessionsFrame.v, 1);
      assert.equal(sessionsFrame.runtimeId, 'rt-agy-1');
      assert.equal(sessionsFrame.runtimeEpoch, 1);
      assert.deepEqual(sessionsFrame.sessions, [{ sessionId: 'conv-core-01', projectId: 'proj-dev-lead', state: 'idle' }]);

      // 2. Heartbeat fires automatically
      const hbFrame = await waitFor(() => center.frames.find((f) => f.op === 'runtime.heartbeat'));
      assert.equal(hbFrame.v, 1);
      assert.equal(hbFrame.runtimeId, 'rt-agy-1');
      assert.equal(hbFrame.runtimeEpoch, 1);

      // 3. Center -> Client runtime.invoke (explicit empty projectId preserved, success ack)
      center.send({
        v: 1,
        op: 'runtime.invoke',
        requestId: 'req-inv-1',
        invocationId: 'inv-01',
        sessionId: 'conv-meta-01',
        projectId: '',
        prompt: '请汇报进度',
        timeoutMs: 12_000,
      });
      const invAck = await waitFor(() => center.frames.find((f) => f.op === 'runtime.invoke.ack' && f.requestId === 'req-inv-1'));
      assert.deepEqual(invAck, {
        v: 1,
        op: 'runtime.invoke.ack',
        requestId: 'req-inv-1',
        invocationId: 'inv-01',
        ok: true,
        accepted: true,
        error: '',
      });
      assert.deepEqual(invokeCalls[0], {
        sessionId: 'conv-meta-01',
        prompt: '请汇报进度',
        projectId: '',
        timeoutMs: 12_000,
      });

      // 4. Center -> Client runtime.invoke error redacts CSRF & LS address
      center.send({
        v: 1,
        op: 'runtime.invoke',
        requestId: 'req-inv-err',
        invocationId: 'inv-02',
        sessionId: 'conv-meta-01',
        projectId: '',
        prompt: '__TRIGGER_ERROR__',
        timeoutMs: 5_000,
      });
      const errAck = await waitFor(() => center.frames.find((f) => f.op === 'runtime.invoke.ack' && f.requestId === 'req-inv-err'));
      assert.equal(errAck.ok, false);
      assert.equal(errAck.accepted, false);
      assert.ok(!errAck.error.includes(secretCsrf));
      assert.ok(!errAck.error.includes(lsUrl));
      assert.ok(errAck.error.includes('[REDACTED]'));

      // 5. Center -> Client runtime.inspect (running + error redaction)
      currentRunState = 'RUN_STATE_RUNNING';
      center.send({ v: 1, op: 'runtime.inspect', requestId: 'req-insp-1', sessionId: 'conv-core-01' });
      const inspAck = await waitFor(() => center.frames.find((f) => f.op === 'runtime.inspect.ack' && f.requestId === 'req-insp-1'));
      assert.deepEqual(inspAck, { v: 1, op: 'runtime.inspect.ack', requestId: 'req-insp-1', ok: true, state: 'running' });

      lsFailWithSecret = true;
      center.send({ v: 1, op: 'runtime.inspect', requestId: 'req-insp-err', sessionId: 'conv-core-01' });
      const inspErr = await waitFor(() => center.frames.find((f) => f.op === 'runtime.inspect.ack' && f.requestId === 'req-insp-err'));
      assert.equal(inspErr.ok, false);
      assert.equal(inspErr.state, 'unknown');
      assert.ok(!inspErr.error.includes(secretCsrf));
      assert.ok(!inspErr.error.includes(lsUrl));
      lsFailWithSecret = false;

      // 6. Drop connection -> automatic exponential-backoff reconnect & fresh epoch=2
      center.dropConnections();
      const reg2 = await waitFor(() => center.frames.filter((f) => f.op === 'runtime.register')[1]);
      assert.ok(reg2);
      await waitFor(() => driver.getState().registered && driver.getState().runtimeEpoch === 2);

      // 7. Strict redline: NO UDS frame ever contains CSRF token or LS address
      const allWire = center.rawLines.join('\n');
      assert.ok(!allWire.includes(secretCsrf), 'UDS wire traffic must NEVER contain ANTIGRAVITY_CSRF_TOKEN');
      assert.ok(!allWire.includes(lsUrl), 'UDS wire traffic must NEVER contain ANTIGRAVITY_LS_ADDRESS');
      assert.ok(!errors.join('\n').includes(secretCsrf), 'Errors must NEVER contain ANTIGRAVITY_CSRF_TOKEN');
    } finally {
      await driver.stop();
      await center.close();
      await closeServer(lsSrv);
      rmSync(tmp, { recursive: true, force: true });
    }
  });

  test('enforces <= 1 MiB frame bound without crashing', {
    skip: process.platform === 'win32' ? 'Unix domain sockets run on POSIX' : false,
  }, async () => {
    const tmp = mkdtempSync(join(tmpdir(), 'dl-fcap-'));
    const sockPath = getRuntimeSocketPath(tmp);
    const center = createMockRuntimeCenter(sockPath, { heartbeatIntervalMs: 5_000 });
    await center.start();

    const errors = [];
    const client = createRuntimeClient({
      socketPath: sockPath,
      runtimeInfo: { harness: 'antigravity', bootId: 'b1', windowId: 'w1', pid: process.pid, projectIds: [], capabilities: [], maxConcurrency: 1 },
      maxFrameBytes: 1024,
      reconnectInitialMs: 40,
      onError: (err) => errors.push(err.message),
    });

    try {
      client.start();
      await waitFor(() => client.getState().registered);
      // Oversized outbound frame rejected cleanly
      const sent = client.reportSessions([{ sessionId: 's1', projectId: 'x'.repeat(2048), state: 'idle' }]);
      assert.equal(sent, false);
      assert.ok(errors.some((e) => e.includes('Outbound runtime frame exceeds')));

      // Oversized inbound frame destroys socket & triggers clean reconnect
      center.send({ v: 1, op: 'runtime.invoke', requestId: 'big', prompt: 'a'.repeat(2048) });
      await waitFor(() => errors.some((e) => e.includes('Inbound runtime')));
    } finally {
      await client.stop();
      await center.close();
      rmSync(tmp, { recursive: true, force: true });
    }
  });

  test('[P0-3] runtime.invoke resolves real projectId for undefined/null/empty and clears ANTIGRAVITY_PROJECT_ID when unresolved', {
    skip: process.platform === 'win32' ? 'Unix domain sockets run on POSIX' : false,
  }, async () => {
    const tmp = mkdtempSync(join(tmpdir(), 'dl-p03-'));
    const sockPath = getRuntimeSocketPath(tmp);
    const logPath = join(tmp, 'agentapi-calls.jsonl');
    const mockExe = makeNodeExecutable(
      tmp,
      'mock-agentapi-p03',
      `import { appendFileSync } from 'node:fs';
const args = process.argv.slice(2);
appendFileSync(${JSON.stringify(logPath)}, JSON.stringify({
  args,
  hasProjectId: Object.prototype.hasOwnProperty.call(process.env, 'ANTIGRAVITY_PROJECT_ID'),
  projectId: process.env.ANTIGRAVITY_PROJECT_ID ?? null,
}) + '\\n');
if (args[0] === 'agentapi' && args[1] === 'get-conversation-metadata') {
  const sid = args[2];
  if (sid === 'conv-ws-99') {
    console.log(JSON.stringify({ response: { conversationMetadata: { metadata: { projectId: 'proj-ws-99' } } } }));
    process.exit(0);
  }
  if (sid === 'conv-meta-00') {
    console.log(JSON.stringify({ response: { conversationMetadata: { metadata: { projectId: '' } } } }));
    process.exit(0);
  }
  console.log(JSON.stringify({ error: 'permission denied or not found' }));
  process.exit(1);
}
if (args[0] === 'agentapi' && args[1] === 'send-message') {
  console.log(JSON.stringify({ response: { delivered: true } }));
  process.exit(0);
}
process.exit(1);
`,
    );

    const center = createMockRuntimeCenter(sockPath, { heartbeatIntervalMs: 5_000 });
    await center.start();
    const driver = createAntigravityHostDriver({
      devLeadHome: tmp,
      env: {
        ...process.env,
        ANTIGRAVITY_AGENTAPI_EXE: mockExe,
        ANTIGRAVITY_LS_ADDRESS: '127.0.0.1:19998',
        ANTIGRAVITY_CSRF_TOKEN: 'csrf-p03',
        ANTIGRAVITY_PROJECT_ID: 'proj-inherited-window',
      },
      sessionSyncIntervalMs: 0,
      reconnectInitialMs: 30,
      getSessionsFn: async () => [],
    });

    try {
      driver.start();
      await waitFor(() => driver.getState().registered);

      // 1. Omitted projectId (undefined) -> resolves real projectId 'proj-ws-99'
      center.send({ v: 1, op: 'runtime.invoke', requestId: 'p03-1', invocationId: 'inv-1', sessionId: 'conv-ws-99', prompt: 'msg1', timeoutMs: 5000 });
      await waitFor(() => center.frames.find((f) => f.op === 'runtime.invoke.ack' && f.requestId === 'p03-1'));

      // 2. Null projectId -> resolves real projectId 'proj-ws-99'
      center.send({ v: 1, op: 'runtime.invoke', requestId: 'p03-2', invocationId: 'inv-2', sessionId: 'conv-ws-99', projectId: null, prompt: 'msg2', timeoutMs: 5000 });
      await waitFor(() => center.frames.find((f) => f.op === 'runtime.invoke.ack' && f.requestId === 'p03-2'));

      // 3. Empty string projectId -> resolves real projectId 'proj-ws-99' instead of clobbering it
      center.send({ v: 1, op: 'runtime.invoke', requestId: 'p03-3', invocationId: 'inv-3', sessionId: 'conv-ws-99', projectId: '', prompt: 'msg3', timeoutMs: 5000 });
      await waitFor(() => center.frames.find((f) => f.op === 'runtime.invoke.ack' && f.requestId === 'p03-3'));

      // 4. Project-less meta lead (metadata returns '') -> clears inherited ANTIGRAVITY_PROJECT_ID
      center.send({ v: 1, op: 'runtime.invoke', requestId: 'p03-4', invocationId: 'inv-4', sessionId: 'conv-meta-00', prompt: 'msg4', timeoutMs: 5000 });
      await waitFor(() => center.frames.find((f) => f.op === 'runtime.invoke.ack' && f.requestId === 'p03-4'));

      // 5. Unresolvable / cross-project session -> clears inherited ANTIGRAVITY_PROJECT_ID to avoid PermissionDenied
      center.send({ v: 1, op: 'runtime.invoke', requestId: 'p03-5', invocationId: 'inv-5', sessionId: 'conv-cross-unknown', prompt: 'msg5', timeoutMs: 5000 });
      await waitFor(() => center.frames.find((f) => f.op === 'runtime.invoke.ack' && f.requestId === 'p03-5'));

      // 6. Explicit non-empty projectId -> bypasses lookup and sets ANTIGRAVITY_PROJECT_ID directly
      center.send({ v: 1, op: 'runtime.invoke', requestId: 'p03-6', invocationId: 'inv-6', sessionId: 'conv-explicit', projectId: 'proj-explicit-77', prompt: 'msg6', timeoutMs: 5000 });
      await waitFor(() => center.frames.find((f) => f.op === 'runtime.invoke.ack' && f.requestId === 'p03-6'));

      const calls = readFileSync(logPath, 'utf-8').trim().split('\n').map((l) => JSON.parse(l));
      const sends = calls.filter((c) => c.args[1] === 'send-message');
      assert.equal(sends.length, 6);
      assert.equal(sends[0].projectId, 'proj-ws-99');
      assert.equal(sends[1].projectId, 'proj-ws-99');
      assert.equal(sends[2].projectId, 'proj-ws-99');
      assert.equal(sends[3].hasProjectId, false);
      assert.equal(sends[4].hasProjectId, false);
      assert.equal(sends[5].projectId, 'proj-explicit-77');
      assert.equal(calls.some((c) => c.args[1] === 'get-conversation-metadata' && c.args[2] === 'conv-explicit'), false);
    } finally {
      await driver.stop();
      await center.close();
      rmSync(tmp, { recursive: true, force: true });
    }
  });
});

describe('server.mjs & router.mjs — standalone vs host mode and legacy WeCom bridge removal', () => {
  test('standalone mode does NOT connect to UDS, does NOT write wecom-bridge.json, and removes /_sidecar/wecom/inbound', async () => {
    const tmp = mkdtempSync(join(tmpdir(), 'dl-std-'));
    let started = null;
    let center = null;
    try {
      if (process.platform !== 'win32') {
        center = createMockRuntimeCenter(getRuntimeSocketPath(tmp));
        await center.start();
      }
      started = startServer({
        devLeadHome: tmp,
        uiToken: 'ui-secret-standalone',
        port: 0,
        env: {},
        registerSignals: false,
        exitOnShutdown: false,
        enableAutoUpdate: false,
      });
      await new Promise((r) => (started.server.listening ? r() : started.server.once('listening', r)));
      const baseUrl = `http://127.0.0.1:${started.server.address().port}`;

      assert.equal(started.hostDriver, null);
      assert.equal(existsSync(join(tmp, 'wecom-bridge.json')), false);

      await new Promise((r) => setTimeout(r, 120));
      if (center) {
        assert.equal(center.frames.length, 0, 'Standalone mode must never connect to dev-lead-runtime.sock');
      }

      // Removed legacy endpoint is no longer mounted (401 without uiToken, 404 with uiToken)
      const unauth = await reqJson(baseUrl, '/_sidecar/wecom/inbound', { method: 'POST', body: { text: 'hi' } });
      assert.equal(unauth.status, 401);
      const authed = await reqJson(baseUrl, '/_sidecar/wecom/inbound', {
        method: 'POST',
        headers: { 'X-Sidecar-Token': 'ui-secret-standalone' },
        body: { text: 'hi' },
      });
      assert.equal(authed.status, 404);
    } finally {
      started?.shutdown();
      if (center) await center.close();
      rmSync(tmp, { recursive: true, force: true });
    }
  });

  test('host mode starts HostDriver, connects to dev-lead-runtime.sock, and disconnects cleanly on shutdown', {
    skip: process.platform === 'win32' ? 'Unix domain sockets run on POSIX' : false,
  }, async () => {
    const tmp = mkdtempSync(join(tmpdir(), 'dl-host-'));
    const sockPath = getRuntimeSocketPath(tmp);
    const center = createMockRuntimeCenter(sockPath, { heartbeatIntervalMs: 5_000 });
    await center.start();

    let started = null;
    try {
      started = startServer({
        devLeadHome: tmp,
        uiToken: 'ui-secret-host',
        port: 0,
        env: {
          ANTIGRAVITY_LS_ADDRESS: '127.0.0.1:19999',
          ANTIGRAVITY_CSRF_TOKEN: 'secret-host-csrf-token',
          ANTIGRAVITY_PROJECT_ID: 'proj-panel',
        },
        hostDriverOptions: {
          sessionSyncIntervalMs: 0,
          reconnectInitialMs: 30,
        },
        registerSignals: false,
        exitOnShutdown: false,
        enableAutoUpdate: false,
      });
      await new Promise((r) => (started.server.listening ? r() : started.server.once('listening', r)));
      assert.ok(started.hostDriver, 'Host mode should instantiate hostDriver');
      assert.equal(existsSync(join(tmp, 'wecom-bridge.json')), false, 'Sidecar must never publish wecom-bridge.json');

      const reg = await waitFor(() => center.frames.find((f) => f.op === 'runtime.register'));
      assert.equal(reg.runtime.harness, 'antigravity');
      assert.deepEqual(reg.runtime.projectIds, ['proj-panel']);
      assert.ok(!center.rawLines.join('\n').includes('secret-host-csrf-token'));
      assert.ok(!center.rawLines.join('\n').includes('127.0.0.1:19999'));

      started.shutdown();
      await waitFor(() => center.sockets.size === 0);
    } finally {
      started?.shutdown();
      await center.close();
      rmSync(tmp, { recursive: true, force: true });
    }
  });

  test('[P1-2] server.mjs discovers real reachable Antigravity sessions via kernel + ConversationService and syncs on register, timer & .rev', {
    skip: process.platform === 'win32' ? 'Unix domain sockets run on POSIX' : false,
  }, async () => {
    const tmp = mkdtempSync(join(tmpdir(), 'dl-p12-'));
    const sockPath = getRuntimeSocketPath(tmp);
    const center = createMockRuntimeCenter(sockPath, { heartbeatIntervalMs: 5_000 });
    await center.start();

    const mockExe = makeNodeExecutable(
      tmp,
      'mock-agentapi-p12',
      `const args = process.argv.slice(2);
if (args[0] === 'agentapi' && args[1] === 'get-conversation-metadata') {
  const map = { 'conv-agy-ok': 'proj-ok-1', 'conv-agy-new': 'proj-new-2' };
  const pid = Object.prototype.hasOwnProperty.call(map, args[2]) ? map[args[2]] : '';
  console.log(JSON.stringify({ response: { conversationMetadata: { metadata: { projectId: pid } } } }));
  process.exit(0);
}
process.exit(1);
`,
    );

    const lsStates = new Map([['conv-agy-ok', 'RUN_STATE_IDLE']]);
    const lsSrv = createHttpServer((req, res) => {
      const chunks = [];
      req.on('data', (c) => chunks.push(c));
      req.on('end', () => {
        const body = JSON.parse(Buffer.concat(chunks).toString('utf-8') || '{}');
        const st = lsStates.get(body.conversationId);
        if (!st) {
          res.writeHead(404, { 'Content-Type': 'application/json' });
          res.end(JSON.stringify({ error: 'conversation not in this window' }));
          return;
        }
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ state: { runState: st } }));
      });
    });
    const { baseUrl: lsUrl } = await listenHttpServer(lsSrv);

    // Seed SQLite with 2 Antigravity leads (1 reachable, 1 unreachable in another window) + 1 Claude lead
    runCoreCli(tmp, ['instance', 'upsert', '--name=lead-agy-ok']);
    runCoreCli(tmp, ['instance', 'claim-owner', '--name=lead-agy-ok', '--session-id=conv-agy-ok', '--harness=antigravity']);
    runCoreCli(tmp, ['instance', 'upsert', '--name=lead-agy-other']);
    runCoreCli(tmp, ['instance', 'claim-owner', '--name=lead-agy-other', '--session-id=conv-agy-404', '--harness=antigravity']);
    runCoreCli(tmp, ['instance', 'upsert', '--name=lead-claude']);
    runCoreCli(tmp, ['instance', 'claim-owner', '--name=lead-claude', '--session-id=claude-sess-1', '--harness=claude']);

    let started = null;
    try {
      // Notice: NO ANTIGRAVITY_CONVERSATION_ID in env and NO custom getSessionsFn!
      started = startServer({
        devLeadHome: tmp,
        uiToken: 'ui-secret-p12',
        port: 0,
        env: {
          ...PY_ENV,
          ANTIGRAVITY_LS_ADDRESS: lsUrl,
          ANTIGRAVITY_CSRF_TOKEN: 'secret-csrf-p12',
          ANTIGRAVITY_AGENTAPI_EXE: mockExe,
        },
        hostDriverOptions: {
          sessionSyncIntervalMs: 120,
          reconnectInitialMs: 30,
        },
        revDebounceMs: 30,
        revPollIntervalMs: 80,
        registerSignals: false,
        exitOnShutdown: false,
        enableAutoUpdate: false,
      });
      await new Promise((r) => (started.server.listening ? r() : started.server.once('listening', r)));

      // 1. Immediately reports reachable Antigravity session (excluding 404 & Claude)
      const firstSess = await waitFor(() =>
        center.frames.find((f) => f.op === 'runtime.sessions' && Array.isArray(f.sessions) && f.sessions.length > 0),
      );
      assert.deepEqual(firstSess.sessions, [
        { sessionId: 'conv-agy-ok', projectId: 'proj-ok-1', state: 'idle' },
      ]);

      // 2. Periodic session sync reflects live ConversationService state transition
      lsStates.set('conv-agy-ok', 'RUN_STATE_RUNNING');
      const runningSess = await waitFor(() =>
        center.frames.find(
          (f) => f.op === 'runtime.sessions' && f.sessions.some((s) => s.sessionId === 'conv-agy-ok' && s.state === 'running'),
        ),
      );
      assert.ok(runningSess);

      // 3. New Antigravity lead bound in SQLite bumps .rev -> revWatcher syncs new session automatically
      lsStates.set('conv-agy-new', 'RUN_STATE_IDLE');
      runCoreCli(tmp, ['instance', 'upsert', '--name=lead-agy-new']);
      runCoreCli(tmp, ['instance', 'claim-owner', '--name=lead-agy-new', '--session-id=conv-agy-new', '--harness=antigravity']);
      const updatedSess = await waitFor(() =>
        center.frames.find(
          (f) => f.op === 'runtime.sessions' && f.sessions.some((s) => s.sessionId === 'conv-agy-new' && s.projectId === 'proj-new-2'),
        ),
      );
      assert.equal(updatedSess.sessions.length, 2);
      assert.ok(!center.rawLines.join('\n').includes('secret-csrf-p12'));
      assert.ok(!center.rawLines.join('\n').includes(lsUrl));
    } finally {
      started?.shutdown();
      await center.close();
      await closeServer(lsSrv);
      rmSync(tmp, { recursive: true, force: true });
    }
  });
});
