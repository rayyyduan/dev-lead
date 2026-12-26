/**
 * Host Layer — Bidirectional JSON-Lines UDS client for `<devLeadHome>/dev-lead-runtime.sock`.
 *
 * Implements the v1 Runtime Registry protocol with automatic registration,
 * 10s heartbeats, exponential-backoff reconnect, strict <= 1 MiB frame bounds,
 * and graceful shutdown. Zero external dependencies — Node.js stdlib only.
 */

import { randomUUID } from 'node:crypto';
import { createConnection } from 'node:net';
import { join } from 'node:path';

export const PROTOCOL_VERSION = 1;
export const RUNTIME_SOCKET_FILENAME = 'dev-lead-runtime.sock';
export const MAX_FRAME_BYTES = 1024 * 1024;
export const DEFAULT_HEARTBEAT_INTERVAL_MS = 10_000;
export const DEFAULT_RECONNECT_INITIAL_MS = 500;
export const DEFAULT_RECONNECT_MAX_MS = 30_000;
export const DEFAULT_REGISTER_TIMEOUT_MS = 10_000;

export function getRuntimeSocketPath(devLeadHome) {
  return join(devLeadHome, RUNTIME_SOCKET_FILENAME);
}

export function createRuntimeClient({
  devLeadHome = '',
  socketPath = '',
  runtimeInfo = {},
  onInvoke = null,
  onInspect = null,
  onRegistered = null,
  onDisconnected = null,
  onError = null,
  token = '',
  redactFn = (s) => String(s || ''),
  heartbeatIntervalMs = DEFAULT_HEARTBEAT_INTERVAL_MS,
  reconnectInitialMs = DEFAULT_RECONNECT_INITIAL_MS,
  reconnectMaxMs = DEFAULT_RECONNECT_MAX_MS,
  registerTimeoutMs = DEFAULT_REGISTER_TIMEOUT_MS,
  maxFrameBytes = MAX_FRAME_BYTES,
} = {}) {
  const targetSocketPath = socketPath || (devLeadHome ? getRuntimeSocketPath(devLeadHome) : '');
  if (!targetSocketPath) {
    throw new Error('createRuntimeClient requires devLeadHome or socketPath');
  }

  const safeError = (err) => {
    if (typeof onError === 'function') {
      const msg = redactFn(err instanceof Error ? err.message : String(err || 'runtime-client error'));
      try { onError(new Error(msg)); } catch { /* ignore listener errors */ }
    }
  };

  let started = false;
  let stopped = false;
  let connected = false;
  let registered = false;
  let socket = null;
  let connSeq = 0;
  let runtimeId = '';
  let runtimeEpoch = 0;
  let leaseTtlMs = 30_000;
  let pendingRegisterReqId = '';
  let activeHeartbeatMs = Math.max(200, Number(heartbeatIntervalMs) || DEFAULT_HEARTBEAT_INTERVAL_MS);
  let reconnectAttempts = 0;
  let activeInvocations = 0;
  let lastHeartbeatAckAtMs = 0;

  let heartbeatTimer = null;
  let registerTimer = null;
  let reconnectTimer = null;
  let rxBuffer = Buffer.alloc(0);

  function clearConnectionTimers() {
    if (heartbeatTimer) { clearInterval(heartbeatTimer); heartbeatTimer = null; }
    if (registerTimer) { clearTimeout(registerTimer); registerTimer = null; }
  }

  function clearAllTimers() {
    clearConnectionTimers();
    if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
  }

  function writeFrame(frame, targetSock = socket) {
    if (!targetSock || targetSock.destroyed || !targetSock.writable) return false;
    const encoded = Buffer.from(`${JSON.stringify(frame)}\n`, 'utf-8');
    if (encoded.length > maxFrameBytes) {
      safeError(new Error(`Outbound runtime frame exceeds ${maxFrameBytes} bytes (${encoded.length})`));
      return false;
    }
    try {
      targetSock.write(encoded);
      return true;
    } catch (err) {
      safeError(err);
      return false;
    }
  }

  function startHeartbeatLoop(sock, mySeq) {
    if (heartbeatTimer) clearInterval(heartbeatTimer);
    heartbeatTimer = setInterval(() => {
      if (stopped || mySeq !== connSeq || !registered || !runtimeId) return;
      writeFrame(
        { v: PROTOCOL_VERSION, op: 'runtime.heartbeat', runtimeId, runtimeEpoch },
        sock,
      );
    }, activeHeartbeatMs);
    if (typeof heartbeatTimer.unref === 'function') heartbeatTimer.unref();
  }

  async function handleInvokeFrame(frame, sock, mySeq) {
    const requestId = String(frame.requestId || '');
    const invocationId = String(frame.invocationId || '');
    activeInvocations += 1;
    let ack;
    try {
      if (typeof onInvoke !== 'function') {
        ack = { ok: false, accepted: false, error: 'runtime.invoke handler not configured' };
      } else {
        const res = await onInvoke(frame);
        ack = {
          ok: Boolean(res?.ok),
          accepted: Boolean(res?.accepted),
          error: redactFn(res?.error || ''),
        };
      }
    } catch (err) {
      ack = {
        ok: false,
        accepted: false,
        error: redactFn(err?.message || 'runtime.invoke failed'),
      };
    } finally {
      activeInvocations = Math.max(0, activeInvocations - 1);
    }
    if (!stopped && mySeq === connSeq) {
      writeFrame(
        {
          v: PROTOCOL_VERSION,
          op: 'runtime.invoke.ack',
          requestId,
          invocationId,
          ok: ack.ok,
          accepted: ack.accepted,
          error: ack.error,
        },
        sock,
      );
    }
  }

  async function handleInspectFrame(frame, sock, mySeq) {
    const requestId = String(frame.requestId || '');
    let result;
    try {
      if (typeof onInspect !== 'function') {
        result = { ok: false, state: 'unknown', error: 'runtime.inspect handler not configured' };
      } else {
        const res = await onInspect(frame);
        result = {
          ok: Boolean(res?.ok),
          state: String(res?.state || 'unknown'),
          error: res?.error ? redactFn(res.error) : '',
        };
      }
    } catch (err) {
      result = {
        ok: false,
        state: 'unknown',
        error: redactFn(err?.message || 'runtime.inspect failed'),
      };
    }
    if (!stopped && mySeq === connSeq) {
      const ackFrame = {
        v: PROTOCOL_VERSION,
        op: 'runtime.inspect.ack',
        requestId,
        ok: result.ok,
        state: result.state,
      };
      if (!result.ok && result.error) ackFrame.error = result.error;
      writeFrame(ackFrame, sock);
    }
  }

  function handleIncomingFrame(frame, sock, mySeq) {
    if (!frame || typeof frame !== 'object' || Array.isArray(frame)) return;
    const op = String(frame.op || '');

    if (op === 'runtime.register.ack') {
      if (pendingRegisterReqId && frame.requestId && frame.requestId !== pendingRegisterReqId) return;
      if (registerTimer) { clearTimeout(registerTimer); registerTimer = null; }
      if (frame.ok === true && typeof frame.runtimeId === 'string' && frame.runtimeId.trim()) {
        runtimeId = frame.runtimeId.trim();
        runtimeEpoch = Number.isInteger(frame.runtimeEpoch) ? frame.runtimeEpoch : (Number(frame.runtimeEpoch) || 1);
        if (Number.isFinite(Number(frame.heartbeatIntervalMs)) && Number(frame.heartbeatIntervalMs) >= 200) {
          activeHeartbeatMs = Math.round(Number(frame.heartbeatIntervalMs));
        }
        if (Number.isFinite(Number(frame.leaseTtlMs)) && Number(frame.leaseTtlMs) >= 1000) {
          leaseTtlMs = Math.round(Number(frame.leaseTtlMs));
        }
        registered = true;
        reconnectAttempts = 0;
        startHeartbeatLoop(sock, mySeq);
        if (typeof onRegistered === 'function') {
          try {
            onRegistered({ runtimeId, runtimeEpoch, heartbeatIntervalMs: activeHeartbeatMs, leaseTtlMs });
          } catch (err) {
            safeError(err);
          }
        }
      } else {
        safeError(new Error(frame.error || frame.errorCode || 'runtime.register rejected by Center'));
        sock.destroy();
      }
      return;
    }

    if (op === 'runtime.heartbeat.ack') {
      if (frame.ok === false) {
        safeError(new Error(frame.error || frame.errorCode || 'runtime.heartbeat rejected by Center'));
        sock.destroy();
        return;
      }
      lastHeartbeatAckAtMs = Date.now();
      return;
    }

    if (op === 'runtime.invoke') {
      void handleInvokeFrame(frame, sock, mySeq);
      return;
    }

    if (op === 'runtime.inspect') {
      void handleInspectFrame(frame, sock, mySeq);
    }
  }

  function processChunk(chunk, sock, mySeq) {
    if (stopped || mySeq !== connSeq) return;
    rxBuffer = rxBuffer.length > 0 ? Buffer.concat([rxBuffer, chunk]) : chunk;

    let nlIdx = rxBuffer.indexOf(0x0a);
    while (nlIdx !== -1) {
      if (nlIdx > maxFrameBytes) {
        rxBuffer = Buffer.alloc(0);
        safeError(new Error(`Inbound runtime frame exceeds ${maxFrameBytes} bytes`));
        sock.destroy();
        return;
      }
      const line = rxBuffer.subarray(0, nlIdx).toString('utf-8').replace(/\r$/, '').trim();
      rxBuffer = rxBuffer.subarray(nlIdx + 1);
      if (line) {
        try {
          handleIncomingFrame(JSON.parse(line), sock, mySeq);
        } catch (err) {
          safeError(new Error(`Invalid JSON frame from Center: ${err.message}`));
        }
      }
      if (stopped || mySeq !== connSeq || sock.destroyed) return;
      nlIdx = rxBuffer.indexOf(0x0a);
    }

    if (rxBuffer.length > maxFrameBytes) {
      rxBuffer = Buffer.alloc(0);
      safeError(new Error(`Inbound runtime buffer exceeds ${maxFrameBytes} bytes without newline`));
      sock.destroy();
    }
  }

  function scheduleReconnect() {
    if (stopped || reconnectTimer) return;
    const base = Math.max(10, Number(reconnectInitialMs) || DEFAULT_RECONNECT_INITIAL_MS);
    const cap = Math.max(base, Number(reconnectMaxMs) || DEFAULT_RECONNECT_MAX_MS);
    const delay = Math.min(cap, Math.round(base * (2 ** Math.min(reconnectAttempts, 16))));
    reconnectAttempts += 1;
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null;
      if (!stopped) connectOnce();
    }, delay);
    if (typeof reconnectTimer.unref === 'function') reconnectTimer.unref();
  }

  function connectOnce() {
    if (stopped) return;
    const mySeq = ++connSeq;
    rxBuffer = Buffer.alloc(0);
    connected = false;
    registered = false;
    runtimeId = '';
    runtimeEpoch = 0;
    pendingRegisterReqId = '';

    const sock = createConnection({ path: targetSocketPath });
    socket = sock;

    sock.on('connect', () => {
      if (stopped || mySeq !== connSeq) { sock.destroy(); return; }
      connected = true;
      const reqId = `reg-${randomUUID().slice(0, 12)}`;
      pendingRegisterReqId = reqId;
      const info = typeof runtimeInfo === 'function' ? runtimeInfo() : runtimeInfo;
      const regFrame = {
        v: PROTOCOL_VERSION,
        op: 'runtime.register',
        requestId: reqId,
        runtime: info,
      };
      if (typeof token === 'string' && token.trim()) regFrame.token = token.trim();
      writeFrame(regFrame, sock);
      registerTimer = setTimeout(() => {
        registerTimer = null;
        if (!stopped && mySeq === connSeq && !registered) {
          safeError(new Error('runtime.register.ack timed out'));
          sock.destroy();
        }
      }, Math.max(200, Number(registerTimeoutMs) || DEFAULT_REGISTER_TIMEOUT_MS));
      if (typeof registerTimer.unref === 'function') registerTimer.unref();
    });

    sock.on('data', (chunk) => processChunk(chunk, sock, mySeq));

    sock.on('error', (err) => {
      if (mySeq !== connSeq) return;
      safeError(err);
    });

    sock.on('close', () => {
      if (mySeq !== connSeq) return;
      clearConnectionTimers();
      const wasRegistered = registered;
      connected = false;
      registered = false;
      runtimeId = '';
      runtimeEpoch = 0;
      rxBuffer = Buffer.alloc(0);
      if (socket === sock) socket = null;
      if (wasRegistered && typeof onDisconnected === 'function') {
        try { onDisconnected(); } catch { /* ignore listener errors */ }
      }
      if (!stopped) scheduleReconnect();
    });
  }

  function start() {
    if (started && !stopped) return;
    started = true;
    stopped = false;
    reconnectAttempts = 0;
    connectOnce();
  }

  function reportSessions(sessions = []) {
    if (stopped || !registered || !runtimeId || !socket || socket.destroyed) return false;
    const normalized = Array.isArray(sessions)
      ? sessions
          .filter((item) => item && typeof item.sessionId === 'string' && item.sessionId.trim())
          .map((item) => ({
            sessionId: item.sessionId.trim(),
            projectId: typeof item.projectId === 'string' ? item.projectId.trim() : '',
            state: typeof item.state === 'string' && item.state.trim() ? item.state.trim() : 'unknown',
          }))
      : [];
    return writeFrame({
      v: PROTOCOL_VERSION,
      op: 'runtime.sessions',
      runtimeId,
      runtimeEpoch,
      sessions: normalized,
    });
  }

  function stop() {
    if (stopped) return Promise.resolve();
    stopped = true;
    clearAllTimers();
    const sock = socket;
    socket = null;
    connected = false;
    registered = false;
    runtimeId = '';
    runtimeEpoch = 0;
    rxBuffer = Buffer.alloc(0);
    if (!sock || sock.destroyed) return Promise.resolve();
    return new Promise((resolve) => {
      let done = false;
      const fin = () => { if (!done) { done = true; resolve(); } };
      sock.once('close', fin);
      sock.end();
      const killTimer = setTimeout(() => {
        if (!sock.destroyed) sock.destroy();
        fin();
      }, 200);
      if (typeof killTimer.unref === 'function') killTimer.unref();
    });
  }

  function getState() {
    return {
      started,
      stopped,
      connected,
      registered,
      runtimeId,
      runtimeEpoch,
      heartbeatIntervalMs: activeHeartbeatMs,
      leaseTtlMs,
      activeInvocations,
      reconnectAttempts,
      lastHeartbeatAckAtMs,
      socketPath: targetSocketPath,
    };
  }

  return {
    start,
    stop,
    close: stop,
    reportSessions,
    getState,
    hasActiveInvocations: () => activeInvocations > 0,
  };
}
