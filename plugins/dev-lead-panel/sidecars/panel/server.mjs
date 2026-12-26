#!/usr/bin/env node
/**
 * Composition Root — Ultra-thin HTTP/SSE Sidecar Gateway for dev-lead.
 * All domain state & computation live exclusively in `core/cli.py` (SQLite WAL).
 */

import { existsSync, mkdirSync, realpathSync } from 'node:fs';
import { createServer } from 'node:http';
import { dirname, resolve as resolvePath } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createKernelClient } from './lib/infra/kernel-client.mjs';
import { createRevWatcher } from './lib/infra/rev-watcher.mjs';
import {
  cleanupPanelUrl, computeSnoozeUntilMs, formatDecisionMessage, getDevLeadHome, writePanelUrlAtomic,
} from './lib/infra/runtime-utils.mjs';
import { createAutoUpdateScheduler, isSupervisedMode, resolveAutoUpdateMode } from './lib/infra/updater-bridge.mjs';
import {
  cleanupWecomBridgeDiscovery,
  generateBridgeToken,
  shouldPublishWecomBridge,
  writeWecomBridgeDiscovery,
} from './lib/infra/wecom-bridge-discovery.mjs';
import { loadPreloadJs } from './lib/http/preload.mjs';
import { createRequestHandler } from './lib/http/router.mjs';
import { createSseHub } from './lib/http/sse.mjs';
import { createWecomBridgeHandler } from './lib/http/wecom-bridge-handler.mjs';

export { computeSnoozeUntilMs, formatDecisionMessage };

const __dirname = dirname(fileURLToPath(import.meta.url));
const BIND_HOST = '127.0.0.1';
const SERVICE_NAME = 'dev-lead-panel';
const SERVICE_VERSION = '0.0.1';
const START_TIME = Date.now();

export function startServer(options = {}) {
  const devLeadHome = getDevLeadHome(options.devLeadHome);
  const uiToken = options.uiToken ?? process.env.ANTIGRAVITY_SIDECAR_UI_TOKEN ?? '';
  const portRaw = options.port !== undefined ? String(options.port) : (process.env.ANTIGRAVITY_SIDECAR_WEB_PORT || '').trim();
  const requestedPort = portRaw ? Number.parseInt(portRaw, 10) : 0;
  if (!Number.isInteger(requestedPort) || requestedPort < 0 || requestedPort > 65535) {
    throw new Error(`Invalid ANTIGRAVITY_SIDECAR_WEB_PORT: ${portRaw}`);
  }

  mkdirSync(devLeadHome, { recursive: true });
  const kernelClient = createKernelClient({ devLeadHome, coreCliPath: options.coreCliPath });
  const sseHub = createSseHub({ keepaliveMs: 15_000 });
  const revWatcher = createRevWatcher(
    devLeadHome,
    ({ rev, reason }) => sseHub.broadcast('state_changed', { ts: Date.now(), rev, reason }),
    { debounceMs: options.revDebounceMs ?? 80, pollIntervalMs: options.revPollIntervalMs ?? 2_000 },
  );
  const supervised = typeof options.supervised === 'boolean' ? options.supervised : isSupervisedMode();
  const getUpdateMode = () => (options.enableAutoUpdate === false ? 'off' : resolveAutoUpdateMode(devLeadHome));
  const autoUpdateEnabled =
    options.enableAutoUpdate !== false && (process.env.DEV_LEAD_AUTO_UPDATE || '').trim().toLowerCase() !== 'off';

  const runtimeEnv = options.env ?? process.env;
  const wecomBridgeEnabled = shouldPublishWecomBridge({ enabled: options.enableWecomBridge, env: runtimeEnv });
  const bridgeToken = wecomBridgeEnabled ? (options.wecomBridgeToken || generateBridgeToken()) : '';
  const wecomBridge = wecomBridgeEnabled
    ? createWecomBridgeHandler({
        bridgeToken,
        kernelClient,
        env: runtimeEnv,
        ...(options.wecomBridgeOptions || {}),
      })
    : null;

  let actualPort = requestedPort, panelUrl = '', panelUrlFile = '', wecomBridgeFile = '', shuttingDown = false, activeRequests = 0;
  let updateScheduler = null, server;

  function cleanupDiscovery() {
    wecomBridge?.close?.();
    cleanupWecomBridgeDiscovery(wecomBridgeFile, { pid: process.pid, token: bridgeToken });
  }

  function shutdown() {
    if (shuttingDown) return;
    shuttingDown = true;
    updateScheduler?.stop();
    revWatcher.close();
    sseHub.closeAll();
    cleanupPanelUrl(panelUrlFile, panelUrl);
    cleanupDiscovery();
    const shouldExit = options.exitOnShutdown !== false;
    if (server?.listening) server.close(() => { if (shouldExit) process.exit(0); });
    else if (shouldExit) process.exit(0);
    if (shouldExit) setTimeout(() => process.exit(0), 2000).unref();
  }

  const onBeforeRestart = typeof options.onBeforeRestart === 'function' ? options.onBeforeRestart : () => { if (supervised) shutdown(); };
  const handler = createRequestHandler({
    panelDir: __dirname, devLeadHome, uiToken, serviceName: SERVICE_NAME, serviceVersion: SERVICE_VERSION,
    bindHost: BIND_HOST, startTime: START_TIME, preloadJs: loadPreloadJs(), kernelClient, revWatcher, sseHub,
    getActualPort: () => actualPort, getPanelUrl: () => panelUrl, getUpdateMode,
    onBeforeRestart, restartDelayMs: options.autoUpdateRestartDelayMs, supervised, wecomBridge,
  });

  server = createServer((req, res) => {
    if (typeof req.url !== 'string' || req.url.split('?')[0] !== '/api/events') {
      activeRequests += 1;
      let done = false;
      const fin = () => { if (!done) { done = true; activeRequests = Math.max(0, activeRequests - 1); } };
      res.once('finish', fin);
      res.once('close', fin);
    }
    return handler(req, res);
  });
  server.once('close', cleanupDiscovery);

  if (autoUpdateEnabled) {
    updateScheduler = createAutoUpdateScheduler({
      devLeadHome, supervised, initialDelayMs: options.autoUpdateInitialDelayMs ?? 15_000,
      intervalMs: options.autoUpdateIntervalMs, busyRetryMs: options.autoUpdateBusyRetryMs,
      restartDelayMs: options.autoUpdateRestartDelayMs,
      hasActiveUndoOrBusy: () => activeRequests > 0 || Boolean(wecomBridge?.hasActiveJobs?.()) || Boolean(options.hasActiveUndoOrBusy?.()),
      onUpdateReady: (st) => sseHub.broadcast('update_available', { ts: Date.now(), ...st, mode: st.mode || getUpdateMode() }),
      onRequestRestart: (r) => {
        sseHub.broadcast('update_available', { ts: Date.now(), status: r.status, available: false, restarting: true, toVersion: r.toVersion || '', toCommit: r.toCommit || '' });
        onBeforeRestart(r);
      },
    });
  }

  if (!shuttingDown) {
    server.listen(requestedPort, BIND_HOST, () => {
      const addr = server.address();
      actualPort = typeof addr === 'object' && addr ? addr.port : requestedPort;
      const baseUrl = `http://${BIND_HOST}:${actualPort}`;
      panelUrl = uiToken ? `${baseUrl}/?token=${encodeURIComponent(uiToken)}` : `${baseUrl}/`;
      try { panelUrlFile = writePanelUrlAtomic(devLeadHome, panelUrl); } catch (e) { console.error(`[${SERVICE_NAME}] .panel-url error: ${e.message}`); }
      if (wecomBridgeEnabled && bridgeToken) {
        try {
          wecomBridgeFile = writeWecomBridgeDiscovery(devLeadHome, { port: actualPort, host: BIND_HOST, token: bridgeToken }).path;
        } catch (e) {
          console.error(`[${SERVICE_NAME}] wecom-bridge.json error: ${e.message}`);
        }
      }
      console.log(`[${SERVICE_NAME}] listening on ${baseUrl}`);
    });
  }

  if (options.registerSignals !== false) { process.on('SIGINT', shutdown); process.on('SIGTERM', shutdown); }
  return { server, shutdown, getPanelUrl: () => panelUrl, updateScheduler, kernelClient, wecomBridge, getWecomBridgeFile: () => wecomBridgeFile };
}

const argv1 = process.argv[1] ? resolvePath(process.argv[1]) : '';
const realpath = typeof realpathSync.native === 'function' ? realpathSync.native : realpathSync;
const normEntry = (p) => (process.platform === 'win32' ? realpath(p).toLowerCase() : realpath(p));
if (argv1 && existsSync(argv1) && normEntry(argv1) === normEntry(fileURLToPath(import.meta.url))) startServer();
