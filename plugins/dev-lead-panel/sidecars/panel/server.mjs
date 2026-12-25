#!/usr/bin/env node
/**
 * Composition Root — Zero-dependency Antigravity Sidecar Web UI server for dev-lead.
 *
 * Layered architecture:
 *   - lib/domain/  : Pure Markdown parser, decision service, snooze & message rules
 *   - lib/infra/   : Atomic fs stores (.snooze.json, .pending-ack.json, .panel-url),
 *                    directory watcher, Antigravity `agentapi` bridge
 *   - lib/http/    : Token/Cookie auth & file whitelist security, preload shim, SSE hub, router
 *
 * Host environment variables:
 *   ANTIGRAVITY_SIDECAR_WEB_PORT  - Loopback port to bind on 127.0.0.1 (0 = ephemeral)
 *   ANTIGRAVITY_SIDECAR_UI_TOKEN  - Shared token required on /api/* and /_sidecar/*
 *   ANTIGRAVITY_AGENTAPI_EXE      - Language server binary (invoked as `<exe> agentapi ...`)
 *   ANTIGRAVITY_LS_ADDRESS        - Language server address
 *   ANTIGRAVITY_CSRF_TOKEN        - Language server CSRF token
 *   DEV_LEAD_HOME                 - Override state directory (default ~/.local/share/dev-lead)
 */

import { mkdirSync, realpathSync } from 'node:fs';
import { createServer } from 'node:http';
import { dirname, resolve as resolvePath } from 'node:path';
import { fileURLToPath } from 'node:url';
import { computeSnoozeUntilMs, formatDecisionMessage, getDevLeadHome } from './lib/domain/parser.mjs';
import { cleanupPanelUrl, writePanelUrlAtomic } from './lib/infra/fs-store.mjs';
import { createAutoUpdateScheduler, resolveAutoUpdateMode } from './lib/infra/updater.mjs';
import { createDirectoryWatcher } from './lib/infra/watcher.mjs';
import { loadPreloadJs } from './lib/http/preload.mjs';
import { createRequestHandler } from './lib/http/router.mjs';
import { createSseHub } from './lib/http/sse.mjs';

export { computeSnoozeUntilMs, formatDecisionMessage };

const __dirname = dirname(fileURLToPath(import.meta.url));
const BIND_HOST = '127.0.0.1';
const SERVICE_NAME = 'dev-lead-panel';
const SERVICE_VERSION = '0.4.0';
const SSE_DEBOUNCE_MS = 200;
const SSE_KEEPALIVE_MS = 15_000;
const DEFAULT_UPDATE_INITIAL_DELAY_MS = 15_000;
const START_TIME = Date.now();

export function startServer(options = {}) {
  const devLeadHome = getDevLeadHome(options.devLeadHome);
  const uiToken = options.uiToken ?? process.env.ANTIGRAVITY_SIDECAR_UI_TOKEN ?? '';
  const portEnv =
    options.port !== undefined ? String(options.port) : (process.env.ANTIGRAVITY_SIDECAR_WEB_PORT || '').trim();
  const requestedPort = portEnv ? Number.parseInt(portEnv, 10) : 0;
  if (!Number.isInteger(requestedPort) || requestedPort < 0 || requestedPort > 65535) {
    throw new Error(`Invalid ANTIGRAVITY_SIDECAR_WEB_PORT: ${portEnv}`);
  }

  const preloadJs = loadPreloadJs();
  let actualPort = requestedPort;
  let panelUrl = '';
  let panelUrlFile = '';
  let shuttingDown = false;
  let activeNonSseRequests = 0;
  let updateScheduler = null;

  mkdirSync(devLeadHome, { recursive: true });
  const sseHub = createSseHub({ keepaliveMs: SSE_KEEPALIVE_MS });
  const dirWatcher = createDirectoryWatcher(
    devLeadHome,
    (reason) => sseHub.broadcast('decisions_updated', { ts: Date.now(), reason }),
    { debounceMs: SSE_DEBOUNCE_MS },
  );

  const envAutoUpdate = (process.env.DEV_LEAD_AUTO_UPDATE || '').trim().toLowerCase();
  const autoUpdateEnabled = options.enableAutoUpdate !== false && envAutoUpdate !== 'off';
  const getUpdateMode = () => (options.enableAutoUpdate === false ? 'off' : resolveAutoUpdateMode(devLeadHome));

  let server;
  function shutdown() {
    if (shuttingDown) return;
    shuttingDown = true;
    updateScheduler?.stop();
    dirWatcher.close();
    sseHub.closeAll();
    cleanupPanelUrl(panelUrlFile, panelUrl);
    if (server) {
      server.close(() => {
        if (options.exitOnShutdown !== false) process.exit(0);
      });
    } else if (options.exitOnShutdown !== false) {
      process.exit(0);
    }
    if (options.exitOnShutdown !== false) {
      setTimeout(() => process.exit(0), 2000).unref();
    }
  }

  const onBeforeRestart =
    typeof options.onBeforeRestart === 'function'
      ? options.onBeforeRestart
      : () => {
          shutdown();
        };

  const requestHandler = createRequestHandler({
    panelDir: __dirname,
    devLeadHome,
    uiToken,
    serviceName: SERVICE_NAME,
    serviceVersion: SERVICE_VERSION,
    bindHost: BIND_HOST,
    startTime: START_TIME,
    preloadJs,
    dirWatcher,
    sseHub,
    getActualPort: () => actualPort,
    getPanelUrl: () => panelUrl,
    getUpdateMode,
    onBeforeRestart,
    restartDelayMs: options.autoUpdateRestartDelayMs,
  });

  server = createServer((req, res) => {
    const isSse = typeof req.url === 'string' && req.url.split('?')[0] === '/api/events';
    if (!isSse) {
      activeNonSseRequests += 1;
      let decremented = false;
      const done = () => {
        if (decremented) return;
        decremented = true;
        activeNonSseRequests = Math.max(0, activeNonSseRequests - 1);
      };
      res.once('finish', done);
      res.once('close', done);
    }
    return requestHandler(req, res);
  });

  if (autoUpdateEnabled) {
    updateScheduler = createAutoUpdateScheduler({
      devLeadHome,
      requireInstallMeta: true,
      initialDelayMs: options.autoUpdateInitialDelayMs ?? DEFAULT_UPDATE_INITIAL_DELAY_MS,
      intervalMs: options.autoUpdateIntervalMs,
      busyRetryMs: options.autoUpdateBusyRetryMs,
      restartDelayMs: options.autoUpdateRestartDelayMs,
      hasActiveUndoOrBusy: () =>
        activeNonSseRequests > 0 ||
        Boolean(typeof options.hasActiveUndoOrBusy === 'function' && options.hasActiveUndoOrBusy()),
      onUpdateReady: (status) => {
        sseHub.broadcast('update_available', {
          ts: Date.now(),
          status: status.status,
          available: Boolean(status.available),
          driftDetected: Boolean(status.driftDetected),
          behindCount: status.behindCount || 0,
          localVersion: status.localVersion || '',
          remoteVersion: status.remoteVersion || '',
          installedVersion: status.installedVersion || '',
          localCommit: status.localCommit || '',
          remoteCommit: status.remoteCommit || '',
          canFastForward: Boolean(status.canFastForward),
          isClean: status.isClean,
          branch: status.branch || '',
          mode: status.mode || getUpdateMode(),
        });
      },
      onRequestRestart: (result) => {
        sseHub.broadcast('update_available', {
          ts: Date.now(),
          status: result.status,
          available: false,
          restarting: true,
          toVersion: result.toVersion || '',
          toCommit: result.toCommit || '',
        });
        onBeforeRestart(result);
      },
    });
  }

  server.listen(requestedPort, BIND_HOST, () => {
    const addr = server.address();
    actualPort = typeof addr === 'object' && addr ? addr.port : requestedPort;
    const baseUrl = `http://${BIND_HOST}:${actualPort}`;
    panelUrl = uiToken ? `${baseUrl}/?token=${encodeURIComponent(uiToken)}` : `${baseUrl}/`;
    try {
      panelUrlFile = writePanelUrlAtomic(devLeadHome, panelUrl);
    } catch (err) {
      console.error(`[${SERVICE_NAME}] failed to write .panel-url: ${err.message}`);
    }
    console.log(`[${SERVICE_NAME}] listening on ${baseUrl}`);
  });

  if (options.registerSignals !== false) {
    process.on('SIGINT', shutdown);
    process.on('SIGTERM', shutdown);
  }

  return { server, shutdown, getPanelUrl: () => panelUrl, updateScheduler };
}

function isDirectMain() {
  if (!process.argv[1]) return false;
  try {
    return realpathSync(resolvePath(process.argv[1])) === realpathSync(fileURLToPath(import.meta.url));
  } catch {
    return resolvePath(process.argv[1]) === fileURLToPath(import.meta.url);
  }
}

if (isDirectMain()) {
  startServer();
}
