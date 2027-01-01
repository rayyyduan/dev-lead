/**
 * HTTP Layer — Thin declarative route dispatcher & static asset host for Dev Lead Panel.
 *
 * Enforces constant-time Token / HttpOnly Cookie auth with 302 query-token stripping,
 * strict static allowlist hosting (including modular `/styles/*.css` & `/client/*.js`),
 * kernel-backed `/api/file` whitelist, Range 206 media streaming, and SSE push.
 */

import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { resolveAutoUpdateMode } from '../infra/updater-bridge.mjs';
import { createApiHandlers } from './api-handlers.mjs';
import { createClientBundler } from './client-bundle.mjs';
import { createPluginHandlers } from './plugin-handlers.mjs';
import {
  buildAuthCookieHeader,
  resolveWhitelistedLeadFile,
  safeTokenEqual,
  sendJson,
  serveFileWithRange,
  validateToken,
} from './security.mjs';

const FAVICON_SVG =
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48" fill="none">' +
  '<rect width="48" height="48" rx="12" fill="#17181b"/>' +
  '<path d="M12 22L15 11.5L21 17.2H27L33 11.5L36 22V28.5C36 34.4 30.8 38 24 38C17.2 38 12 34.4 12 28.5V22Z" stroke="#c8b89d" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>' +
  '<path d="M19.2 26.8L22.5 30L29.2 23.3" stroke="#c8b89d" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>' +
  '</svg>';

const STYLE_MODULES = [
  'tokens.css',
  'topbar.css',
  'popovers.css',
  'layout.css',
  'quicklook.css',
  'decision.css',
  'composer.css',
  'feedback.css',
  'overview.css',
  'overview-details.css',
  'overview-tree.css',
  'overview-drawer.css',
  'plugin-slots.css',
  'mobile.css',
];

const CLIENT_MODULES = [
  'markdown.js',
  'format.js',
  'theme.js',
  'store.js',
  'api.js',
  'boot-recovery.js',
  'quicklook.js',
  'render-shared.js',
  'render-plugin-slots.js',
  'render-chrome.js',
  'render-queue.js',
  'render-decision.js',
  'overview-tree-model.js',
  'overview-drawer.js',
  'overview-secondary.js',
  'render-overview.js',
  'mobile-model.js',
  'mobile-controller.js',
  'render-mobile.js',
  'renderer.js',
  'theme-sync.js',
  'popovers.js',
  'update-controller.js',
  'keyboard.js',
];

function buildStaticAssetMap(panelDir) {
  const assets = {
    '/': { path: join(panelDir, 'index.html'), type: 'text/html; charset=utf-8', isHtml: true },
    '/index.html': { path: join(panelDir, 'index.html'), type: 'text/html; charset=utf-8', isHtml: true },
    '/manifest.webmanifest': { path: join(panelDir, 'manifest.webmanifest'), type: 'application/manifest+json; charset=utf-8' },
    '/boot-guard.js': { path: join(panelDir, 'boot-guard.js'), type: 'application/javascript; charset=utf-8' },
    '/app.js': { path: join(panelDir, 'app.js'), type: 'application/javascript; charset=utf-8' },
  };
  for (const file of STYLE_MODULES) {
    assets[`/styles/${file}`] = {
      path: join(panelDir, 'styles', file),
      type: 'text/css; charset=utf-8',
    };
  }
  for (const file of CLIENT_MODULES) {
    assets[`/client/${file}`] = {
      path: join(panelDir, 'client', file),
      type: 'application/javascript; charset=utf-8',
    };
  }
  return assets;
}

export function createRequestHandler({
  panelDir,
  devLeadHome,
  uiToken,
  serviceName,
  serviceVersion,
  bindHost,
  startTime,
  preloadJs,
  kernelClient,
  revWatcher,
  sseHub,
  getActualPort,
  getPanelUrl,
  getUpdateMode = () => resolveAutoUpdateMode(devLeadHome),
  onBeforeRestart = null,
  restartDelayMs,
  supervised,
}) {
  const staticAssets = buildStaticAssetMap(panelDir);
  const clientBundler = createClientBundler(panelDir);

  function broadcastStateChanged(reason = 'update') {
    sseHub.broadcast('state_changed', { ts: Date.now(), rev: revWatcher?.getRev?.() || '', reason });
  }

  async function getEvidencePaths(leadName) {
    const snap = await kernelClient.getDecisionsSnapshot({
      lead: leadName,
      includeSnoozed: true,
      includeInFlight: true,
    });
    const paths = [];
    for (const dec of snap?.decisions || []) {
      for (const ev of dec?.evidences || []) {
        if (typeof ev?.path === 'string' && ev.path.trim()) {
          paths.push(ev.path.trim());
        }
      }
    }
    return paths;
  }

  const api = createApiHandlers({
    devLeadHome,
    kernelClient,
    getPanelUrl,
    getUpdateMode,
    onBeforeRestart,
    restartDelayMs,
    supervised,
    broadcastStateChanged,
  });
  const pluginApi = createPluginHandlers({ kernelClient, broadcastStateChanged });

  return async function handleRequest(req, res) {
    try {
      const actualPort = getActualPort();
      const url = new URL(req.url || '/', `http://${bindHost}:${actualPort || 80}`);
      const pathname = url.pathname;

      if (req.method === 'GET' && pathname === '/health') {
        sendJson(res, 200, {
          ok: true,
          service: serviceName,
          version: serviceVersion,
          port: actualPort,
          pid: process.pid,
          devLeadHome,
          tokenRequired: Boolean(uiToken),
          updateMode: getUpdateMode(),
          uptimeMs: Date.now() - startTime,
        });
        return;
      }

      if (req.method === 'GET' && pathname === '/favicon.svg') {
        res.writeHead(200, {
          'Content-Type': 'image/svg+xml; charset=utf-8',
          'Cache-Control': 'public, max-age=3600',
          'X-Content-Type-Options': 'nosniff',
        });
        res.end(FAVICON_SVG);
        return;
      }

      if (req.method === 'GET' && pathname === '/favicon.ico') {
        res.writeHead(204, { 'Cache-Control': 'public, max-age=3600' });
        res.end();
        return;
      }

      if (req.method === 'GET' && pathname === '/preload.js') {
        res.writeHead(200, {
          'Content-Type': 'application/javascript; charset=utf-8',
          'Cache-Control': 'no-store',
          'X-Content-Type-Options': 'nosniff',
        });
        res.end(preloadJs);
        return;
      }

      if (req.method === 'GET' && pathname === '/app.bundle.js') {
        let bundleCode;
        try {
          bundleCode = clientBundler.getBundle();
        } catch (bundleErr) {
          console.error('[dev-lead-panel] failed to build /app.bundle.js:', bundleErr?.message || bundleErr);
          sendJson(res, 500, { ok: false, error: 'Client bundle unavailable' });
          return;
        }
        res.writeHead(200, {
          'Content-Type': 'application/javascript; charset=utf-8',
          'Cache-Control': 'no-store',
          'X-Content-Type-Options': 'nosniff',
        });
        res.end(bundleCode);
        return;
      }

      if (req.method === 'GET' && Object.hasOwn(staticAssets, pathname)) {
        const asset = staticAssets[pathname];
        const headers = {
          'Content-Type': asset.type,
          'Cache-Control': 'no-store',
          'X-Content-Type-Options': 'nosniff',
        };
        if (asset.isHtml) {
          headers['Referrer-Policy'] = 'no-referrer';
          const queryTok = url.searchParams.get('token') || '';
          if (uiToken && queryTok && safeTokenEqual(uiToken, queryTok)) {
            headers['Set-Cookie'] = buildAuthCookieHeader(uiToken);
            if (req.headers['sec-fetch-dest'] === 'document') {
              const cleanParams = new URLSearchParams(url.searchParams);
              cleanParams.delete('token');
              const qs = cleanParams.toString();
              res.writeHead(302, {
                Location: qs ? `${pathname}?${qs}` : pathname,
                'Set-Cookie': headers['Set-Cookie'],
                'Cache-Control': 'no-store',
                'Referrer-Policy': 'no-referrer',
              });
              res.end();
              return;
            }
          }
        }
        res.writeHead(200, headers);
        res.end(readFileSync(asset.path, 'utf-8'));
        return;
      }

      const isProtected = pathname.startsWith('/api/') || pathname.startsWith('/_sidecar/');
      if (isProtected && !validateToken(req, url, uiToken)) {
        sendJson(res, 401, { ok: false, error: 'unauthorized' });
        return;
      }

      if (req.method === 'GET' && pathname === '/api/events') {
        sseHub.addClient(req, res, () => revWatcher?.refresh?.());
        return;
      }

      if ((req.method === 'GET' || req.method === 'HEAD') && pathname === '/api/file') {
        const resolved = await resolveWhitelistedLeadFile(
          devLeadHome,
          url.searchParams.get('lead') || '',
          url.searchParams.get('path') || '',
          { getEvidencePaths },
        );
        if (resolved.status !== 200) {
          sendJson(res, resolved.status, { ok: false, error: resolved.error });
          return;
        }
        serveFileWithRange(req, res, resolved.path, resolved.size);
        return;
      }

      if (req.method === 'GET' && pathname === '/api/decisions') return await api.handleGetDecisions(req, res, url);
      if (req.method === 'GET' && pathname === '/api/overview') return await api.handleGetOverview(req, res, url);
      if (req.method === 'GET' && pathname === '/api/state') return await api.handleGetState(req, res, url);
      if (req.method === 'GET' && pathname === '/api/update/status') return await api.handleUpdateStatus(req, res, url);
      if (req.method === 'GET' && pathname === '/api/plugins') return await pluginApi.handleGetPlugins(req, res, url);

      if (req.method === 'POST' && (pathname === '/api/decide' || pathname === '/api/decision')) {
        return await api.handleDecisionSubmit(req, res);
      }
      if (req.method === 'POST' && (pathname === '/api/decisions/undo' || pathname === '/api/decision/undo')) {
        return await api.handleDecisionUndo(req, res);
      }
      if (req.method === 'POST' && pathname === '/api/snooze') return await api.handleSnooze(req, res);
      if (req.method === 'POST' && pathname === '/api/unsnooze') return await api.handleUnsnooze(req, res);
      if (req.method === 'POST' && pathname === '/api/pending-ack/clear') return await api.handleClearPendingAck(req, res);
      if (req.method === 'POST' && pathname === '/api/update/apply') return await api.handleUpdateApply(req, res);
      if (req.method === 'POST' && pathname.startsWith('/api/plugins/') && pathname.endsWith('/action')) {
        const match = pathname.match(/^\/api\/plugins\/([^/]+)\/action$/);
        if (match) {
          let pluginId = match[1];
          try { pluginId = decodeURIComponent(pluginId); } catch { /* validated in handler */ }
          return await pluginApi.handlePluginAction(req, res, pluginId);
        }
      }
      if (req.method === 'POST' && pathname === '/_sidecar/get-conversation-metadata') {
        return await api.handleSidecarMetadata(req, res);
      }
      if (req.method === 'POST' && pathname === '/_sidecar/send-message') {
        return await api.handleSidecarSendMessage(req, res);
      }

      sendJson(res, 404, { ok: false, error: 'Not found' });
    } catch (err) {
      sendJson(res, err.statusCode || 500, { ok: false, error: err.message || 'Internal error' });
    }
  };
}
