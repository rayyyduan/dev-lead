/**
 * HTTP Layer — Declarative route dispatcher for Dev Lead Sidecar Panel.
 */

import { existsSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import {
  computeSnoozeUntilMs,
  formatDecisionMessage,
  isValidConvId,
  isValidInstanceName,
  isValidModel,
} from '../domain/parser.mjs';
import { buildDecisionsResponse, buildOverviewResponse, loadDevLeadState } from '../domain/decisions-service.mjs';
import { appendAuditEvent } from '../infra/audit-log.mjs';
import {
  clearPendingAck,
  loadPendingAckMap,
  loadSnoozeMap,
  normalizeHarness,
  readInstanceOwnerMeta,
  recordPendingAck,
  saveSnoozeMap,
} from '../infra/fs-store.mjs';
import { dispatchDecision } from '../infra/harness-transport.mjs';
import {
  applyUpdate,
  checkForUpdates,
  createEmptyUpdateState,
  readInstallMeta,
  resolveAutoUpdateMode,
} from '../infra/updater.mjs';
import { execAgentApi } from '../infra/agentapi.mjs';
import {
  buildAuthCookieHeader,
  readJsonBody,
  resolveAllowedMediaFile,
  resolveWhitelistedLeadFile,
  safeTokenEqual,
  sendJson,
  serveFileWithRange,
  validateToken,
} from './security.mjs';

const DECIDE_DEDUP_WINDOW_MS = 5_000;

const UPDATE_CONFLICT_STATUSES = new Set([
  'in_progress',
  'skipped_dirty',
  'skipped_diverged',
  'skipped_branch',
  'skipped_not_git',
  'skipped_no_remote',
  'skipped_no_meta',
]);

function formatUpdateFailureReason(result) {
  const status = result?.status || 'error';
  switch (status) {
    case 'in_progress':
      return '已有更新任务正在执行中，请稍候再试';
    case 'skipped_dirty':
      return '工作区有未提交改动，已中止更新，请先提交或暂存本地修改';
    case 'skipped_diverged':
      return '本地分支与远程存在分叉，无法安全 fast-forward，请手动同步仓库';
    case 'skipped_branch':
      return `当前分支（${result?.branch || 'detached HEAD'}）非受控主分支，已安全跳过自动更新`;
    case 'skipped_not_git':
      return '安装来源目录不存在或不是有效的 Git 仓库，无法自动更新';
    case 'skipped_no_remote':
      return '仓库未配置 origin 远程地址，无法拉取远程更新';
    case 'skipped_no_meta':
      return '未找到安装元信息（.install-meta.json），请先运行 install.sh 完成安装';
    case 'offline':
      return '无法连接远程仓库，请检查网络后重试';
    default:
      return result?.error ? `更新失败：${result.error}` : '更新执行失败，请稍后重试';
  }
}

const FAVICON_SVG =
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48" fill="none">' +
  '<rect width="48" height="48" rx="12" fill="#17181b"/>' +
  '<path d="M12 22L15 11.5L21 17.2H27L33 11.5L36 22V28.5C36 34.4 30.8 38 24 38C17.2 38 12 34.4 12 28.5V22Z" stroke="#c8b89d" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>' +
  '<path d="M19.2 26.8L22.5 30L29.2 23.3" stroke="#c8b89d" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>' +
  '</svg>';

export function createRequestHandler({
  panelDir,
  devLeadHome,
  uiToken,
  serviceName,
  serviceVersion,
  bindHost,
  startTime,
  preloadJs,
  dirWatcher,
  sseHub,
  getActualPort,
  getPanelUrl,
  getUpdateMode = () => resolveAutoUpdateMode(devLeadHome),
  onBeforeRestart = null,
  restartDelayMs,
}) {
  const staticAssets = {
    '/': { path: join(panelDir, 'index.html'), type: 'text/html; charset=utf-8', isHtml: true },
    '/index.html': { path: join(panelDir, 'index.html'), type: 'text/html; charset=utf-8', isHtml: true },
    '/styles.css': { path: join(panelDir, 'styles.css'), type: 'text/css; charset=utf-8' },
    '/app.js': { path: join(panelDir, 'app.js'), type: 'application/javascript; charset=utf-8' },
    '/client/format.js': { path: join(panelDir, 'client', 'format.js'), type: 'application/javascript; charset=utf-8' },
    '/client/store.js': { path: join(panelDir, 'client', 'store.js'), type: 'application/javascript; charset=utf-8' },
    '/client/api.js': { path: join(panelDir, 'client', 'api.js'), type: 'application/javascript; charset=utf-8' },
    '/client/quicklook.js': { path: join(panelDir, 'client', 'quicklook.js'), type: 'application/javascript; charset=utf-8' },
    '/client/renderer.js': { path: join(panelDir, 'client', 'renderer.js'), type: 'application/javascript; charset=utf-8' },
  };

  const decideDedupMap = new Map();

  function broadcastUpdated(reason = 'update') {
    sseHub.broadcast('decisions_updated', { ts: Date.now(), reason });
  }

  return async function handleRequest(req, res) {
    try {
      const actualPort = getActualPort();
      const panelUrl = getPanelUrl();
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
            // Strip token from standalone top-level browser address bar via 302 redirect.
            if (req.headers['sec-fetch-dest'] === 'document') {
              const cleanParams = new URLSearchParams(url.searchParams);
              cleanParams.delete('token');
              const qs = cleanParams.toString();
              const location = qs ? `${pathname}?${qs}` : pathname;
              res.writeHead(302, {
                Location: location,
                'Set-Cookie': headers['Set-Cookie'],
                'Cache-Control': 'no-store',
                'Referrer-Policy': 'no-referrer',
              });
              res.end();
              return;
            }
          }
        }
        const content = readFileSync(asset.path, 'utf-8');
        res.writeHead(200, headers);
        res.end(content);
        return;
      }

      const isProtectedRoute = pathname.startsWith('/api/') || pathname.startsWith('/_sidecar/');
      if (isProtectedRoute && !validateToken(req, url, uiToken)) {
        sendJson(res, 401, { ok: false, error: 'unauthorized' });
        return;
      }

      if (req.method === 'GET' && pathname === '/api/update/status') {
        const forceParam = (url.searchParams.get('force') || '').trim().toLowerCase();
        const force = forceParam === '1' || forceParam === 'true';
        const mode = getUpdateMode();
        if (mode === 'off') {
          sendJson(res, 200, {
            ok: true,
            ...createEmptyUpdateState(),
            mode: 'off',
            skipped: true,
            cached: false,
            status: 'off',
          });
          return;
        }
        const meta = readInstallMeta(devLeadHome);
        if (!meta || !meta.repoDir) {
          sendJson(res, 200, {
            ok: true,
            ...createEmptyUpdateState(),
            mode,
            skipped: true,
            cached: false,
            status: 'skipped_no_meta',
            error: '',
          });
          return;
        }
        if (!existsSync(meta.repoDir)) {
          sendJson(res, 200, {
            ok: true,
            ...createEmptyUpdateState(),
            mode,
            skipped: true,
            cached: false,
            installedVersion: meta.installedVersion || '',
            installedCommit: meta.installedCommit || '',
            status: 'skipped_not_git',
            error: 'Repository directory not found',
          });
          return;
        }
        const status = await checkForUpdates(devLeadHome, { force });
        sendJson(res, 200, { ok: true, ...status });
        return;
      }

      if (req.method === 'POST' && pathname === '/api/update/apply') {
        const body = await readJsonBody(req);
        const forceSync = body.forceSync === true;
        const meta = readInstallMeta(devLeadHome);
        if (!meta || !meta.repoDir) {
          const reason = formatUpdateFailureReason({ status: 'skipped_no_meta' });
          sendJson(res, 409, {
            ok: false,
            status: 'skipped_no_meta',
            restartRecommended: false,
            error: reason,
            detail: 'Missing .install-meta.json',
          });
          return;
        }
        if (!existsSync(meta.repoDir)) {
          const reason = formatUpdateFailureReason({ status: 'skipped_not_git' });
          sendJson(res, 409, {
            ok: false,
            status: 'skipped_not_git',
            restartRecommended: false,
            error: reason,
            detail: 'Repository directory not found',
          });
          return;
        }

        const applyOpts = {
          forceSync,
          onBeforeRestart,
        };
        if (typeof restartDelayMs === 'number' && Number.isFinite(restartDelayMs) && restartDelayMs >= 0) {
          applyOpts.restartDelayMs = restartDelayMs;
        }

        const result = await applyUpdate(devLeadHome, applyOpts);
        if (result.ok) {
          sendJson(res, 200, result);
          return;
        }
        const httpStatus = UPDATE_CONFLICT_STATUSES.has(result.status) ? 409 : 500;
        const reason = formatUpdateFailureReason(result);
        sendJson(res, httpStatus, {
          ...result,
          ok: false,
          error: reason,
          detail: result.error || '',
        });
        return;
      }

      if (req.method === 'GET' && pathname === '/api/decisions') {
        const convId = url.searchParams.get('conversationId') || process.env.ANTIGRAVITY_CONVERSATION_ID || '';
        const scopeParam = url.searchParams.get('scope') || '';
        const leadParam = url.searchParams.get('lead') || '';
        const includeSnoozedParam = url.searchParams.get('includeSnoozed') || '0';
        const includeInFlightParam = url.searchParams.get('includeInFlight') || '0';
        const includeSnoozed = includeSnoozedParam === '1' || includeSnoozedParam === 'true';
        const includeInFlight = includeInFlightParam === '1' || includeInFlightParam === 'true';

        sendJson(
          res,
          200,
          buildDecisionsResponse(devLeadHome, {
            conversationId: convId,
            scopeParam,
            leadParam,
            includeSnoozed,
            includeInFlight,
            panelUrl,
          }),
        );
        return;
      }

      if (req.method === 'GET' && pathname === '/api/overview') {
        const convId = url.searchParams.get('conversationId') || process.env.ANTIGRAVITY_CONVERSATION_ID || '';
        const scopeParam = url.searchParams.get('scope') || '';
        const leadParam = url.searchParams.get('lead') || '';

        sendJson(
          res,
          200,
          buildOverviewResponse(devLeadHome, {
            conversationId: convId,
            scopeParam,
            leadParam,
          }),
        );
        return;
      }

      if (req.method === 'GET' && pathname === '/api/events') {
        sseHub.addClient(req, res, () => dirWatcher.refresh());
        return;
      }

      if (req.method === 'GET' && pathname === '/api/state') {
        const convId = url.searchParams.get('conversationId') || process.env.ANTIGRAVITY_CONVERSATION_ID || '';
        const requestedInstance = url.searchParams.get('instance') || '';
        sendJson(res, 200, loadDevLeadState(devLeadHome, convId, requestedInstance));
        return;
      }

      if ((req.method === 'GET' || req.method === 'HEAD') && pathname === '/api/file') {
        const lead = url.searchParams.get('lead') || '';
        const rawPath = url.searchParams.get('path') || '';
        const resolved = resolveWhitelistedLeadFile(devLeadHome, lead, rawPath);
        if (resolved.status !== 200) {
          sendJson(res, resolved.status, { ok: false, error: resolved.error });
          return;
        }
        serveFileWithRange(req, res, resolved.path, resolved.size);
        return;
      }

      if ((req.method === 'GET' || req.method === 'HEAD') && pathname === '/api/media') {
        const rawPath = url.searchParams.get('path') || '';
        const convId = url.searchParams.get('conversationId') || '';
        const media = resolveAllowedMediaFile(devLeadHome, rawPath, convId);
        if (!media) {
          sendJson(res, 404, { ok: false, error: 'Media file not found or outside allowed directory' });
          return;
        }
        serveFileWithRange(req, res, media.path, media.size);
        return;
      }

      if (req.method === 'POST' && pathname === '/api/snooze') {
        const body = await readJsonBody(req);
        const leadName = String(body.leadName || '').trim();
        const decisionId = String(body.decisionId || '').trim();
        const key = String(body.key || (leadName && decisionId ? `${leadName}::${decisionId}` : '')).trim();
        if (!key) {
          sendJson(res, 400, { ok: false, error: 'Missing decision key or leadName/decisionId' });
          return;
        }
        const nowMs = Date.now();
        const untilMs = computeSnoozeUntilMs(body.duration, body.untilMs, nowMs);
        if (!untilMs) {
          sendJson(res, 400, { ok: false, error: 'Invalid snooze duration (expected 15m, 1h, tomorrow, or future untilMs)' });
          return;
        }
        const resolvedLeadName = leadName || key.split('::')[0] || '';
        const resolvedDecisionId = decisionId || key.split('::').slice(1).join('::') || '';
        const duration = String(body.duration || 'custom');
        const map = loadSnoozeMap(devLeadHome, nowMs);
        map[key] = {
          untilMs,
          createdAtMs: nowMs,
          leadName: resolvedLeadName,
          decisionId: resolvedDecisionId,
          duration,
        };
        saveSnoozeMap(devLeadHome, map);
        if (resolvedLeadName) {
          appendAuditEvent(devLeadHome, resolvedLeadName, {
            type: 'decision_snoozed',
            key,
            decisionId: resolvedDecisionId || null,
            duration,
            untilMs,
          });
        }
        broadcastUpdated('snooze');
        sendJson(res, 200, { ok: true, key, untilMs });
        return;
      }

      if (req.method === 'POST' && pathname === '/api/unsnooze') {
        const body = await readJsonBody(req);
        const nowMs = Date.now();
        const map = loadSnoozeMap(devLeadHome, nowMs);
        let restoredCount = 0;

        if (body.all === true) {
          const targetLead = String(body.leadName || '').trim();
          for (const k of Object.keys(map)) {
            if (!targetLead || map[k].leadName === targetLead || k.startsWith(`${targetLead}::`)) {
              delete map[k];
              restoredCount += 1;
            }
          }
        } else {
          const leadName = String(body.leadName || '').trim();
          const decisionId = String(body.decisionId || '').trim();
          const key = String(body.key || (leadName && decisionId ? `${leadName}::${decisionId}` : '')).trim();
          if (!key) {
            sendJson(res, 400, { ok: false, error: 'Missing key or all=true' });
            return;
          }
          if (Object.hasOwn(map, key)) {
            delete map[key];
            restoredCount = 1;
          }
        }

        saveSnoozeMap(devLeadHome, map);
        broadcastUpdated('unsnooze');
        sendJson(res, 200, { ok: true, restoredCount });
        return;
      }

      if (req.method === 'POST' && pathname === '/api/pending-ack/clear') {
        const body = await readJsonBody(req);
        const all = body.all === true;
        const leadName = String(body.leadName || '').trim();
        const decisionId = String(body.decisionId || '').trim();
        const key = String(body.key || (leadName && decisionId ? `${leadName}::${decisionId}` : '')).trim();
        if (!all && !key) {
          sendJson(res, 400, { ok: false, error: 'Missing key or all=true' });
          return;
        }

        let affectedByLead = null;
        if (all && !leadName) {
          affectedByLead = new Map();
          const currentMap = loadPendingAckMap(devLeadHome);
          for (const [k, entry] of Object.entries(currentMap)) {
            const targetLead = String(entry?.leadName || k.split('::')[0] || '').trim();
            if (!targetLead) continue;
            affectedByLead.set(targetLead, (affectedByLead.get(targetLead) || 0) + 1);
          }
        }

        const clearedCount = clearPendingAck(devLeadHome, { key, all, leadName });
        if (clearedCount > 0) {
          if (all) {
            if (leadName) {
              appendAuditEvent(devLeadHome, leadName, {
                type: 'ack_cleared',
                all: true,
                clearedCount,
              });
            } else if (affectedByLead) {
              for (const [targetLead, count] of affectedByLead.entries()) {
                appendAuditEvent(devLeadHome, targetLead, {
                  type: 'ack_cleared',
                  all: true,
                  clearedCount: count,
                });
              }
            }
          } else {
            const resolvedLeadName = leadName || key.split('::')[0] || '';
            const resolvedDecisionId = decisionId || key.split('::').slice(1).join('::') || '';
            if (resolvedLeadName) {
              appendAuditEvent(devLeadHome, resolvedLeadName, {
                type: 'ack_cleared',
                key,
                decisionId: resolvedDecisionId || null,
                clearedCount,
              });
            }
          }
          broadcastUpdated('ack_cleared');
        }
        sendJson(res, 200, { ok: true, clearedCount });
        return;
      }

      if (req.method === 'POST' && pathname === '/api/decide') {
        const body = await readJsonBody(req);
        const leadName = String(body.leadName || '').trim();
        const decisionId = String(body.decisionId || '').trim();
        const title = String(body.title || '').trim();
        const selectedOption = String(body.selectedOption || '').trim();
        const note = String(body.note || '').trim();
        const rawMessage = String(body.message || '').trim();
        const model = typeof body.model === 'string' && body.model.trim() ? body.model.trim() : '';
        const asUser = body.asUser !== false;

        let conversationId = '';
        let harness = 'antigravity';
        let ownerCwd = '';
        if (leadName) {
          if (!isValidInstanceName(leadName)) {
            sendJson(res, 400, { ok: false, error: 'Invalid leadName' });
            return;
          }
          const ownerMeta = readInstanceOwnerMeta(devLeadHome, leadName);
          conversationId = ownerMeta.conversationId;
          harness = ownerMeta.harness;
          ownerCwd = ownerMeta.cwd;
        } else {
          harness = normalizeHarness(body.harness, 'antigravity');
        }
        if (!conversationId) {
          conversationId = String(body.conversationId || process.env.ANTIGRAVITY_CONVERSATION_ID || '').trim();
        }
        const requiresConvId = harness === 'antigravity' || !leadName;
        if (requiresConvId && !isValidConvId(conversationId)) {
          sendJson(res, 400, { ok: false, error: 'Missing or invalid target conversationId' });
          return;
        }
        if (model && !isValidModel(model)) {
          sendJson(res, 400, { ok: false, error: 'Invalid model identifier' });
          return;
        }

        const finalMessage =
          selectedOption || note
            ? formatDecisionMessage({ decisionId, title, selectedOption, note })
            : rawMessage;

        if (!finalMessage) {
          sendJson(res, 400, { ok: false, error: 'Decision message must not be empty' });
          return;
        }

        // 5-second in-memory deduplication lock
        const nowMs = Date.now();
        for (const [k, ts] of decideDedupMap.entries()) {
          if (nowMs - ts >= DECIDE_DEDUP_WINDOW_MS) {
            decideDedupMap.delete(k);
          }
        }
        const dedupKey =
          leadName && decisionId ? `${leadName}::${decisionId}` : `${leadName || conversationId}::${finalMessage}`;
        const prevTs = decideDedupMap.get(dedupKey);
        if (prevTs !== undefined && nowMs - prevTs < DECIDE_DEDUP_WINDOW_MS) {
          sendJson(res, 409, {
            ok: false,
            duplicate: true,
            error: 'Duplicate decision submitted within 5s window',
          });
          return;
        }
        decideDedupMap.set(dedupKey, nowMs);

        const requestedProjectId =
          typeof body.projectId === 'string' && body.projectId.trim() ? body.projectId.trim() : '';

        try {
          const dispatched = await dispatchDecision({
            devLeadHome,
            leadName,
            conversationId,
            harness,
            message: finalMessage,
            decisionId,
            title,
            selectedOption,
            note,
            asUser,
            model,
            projectId: requestedProjectId,
            cwd: ownerCwd,
          });
          const resolvedHarness = dispatched.harness;
          const delivery = dispatched.delivery;
          const projectId = dispatched.projectId || null;
          const result = dispatched.result;

          if (leadName && decisionId) {
            const decisionKey = `${leadName}::${decisionId}`;
            const map = loadSnoozeMap(devLeadHome, Date.now());
            if (Object.hasOwn(map, decisionKey)) {
              delete map[decisionKey];
              saveSnoozeMap(devLeadHome, map);
            }
            recordPendingAck(devLeadHome, {
              key: decisionKey,
              leadName,
              decisionId,
              title,
              owner: conversationId,
              harness: resolvedHarness,
              delivery,
              selectedOption,
              note,
              message: finalMessage,
            });
            broadcastUpdated('decide');
          }
          if (leadName) {
            appendAuditEvent(devLeadHome, leadName, {
              type: 'decision_sent',
              decisionId: decisionId || null,
              title: title || '',
              selectedOption: selectedOption || '',
              note: note || '',
              conversationId,
              harness: resolvedHarness,
              delivery,
            });
          }
          sendJson(res, 200, {
            ok: true,
            conversationId,
            leadName: leadName || null,
            decisionId: decisionId || null,
            message: finalMessage,
            asUser,
            harness: resolvedHarness,
            delivery,
            projectId,
            result,
          });
        } catch (err) {
          decideDedupMap.delete(dedupKey);
          const status = err.statusCode && Number.isInteger(err.statusCode) ? err.statusCode : 502;
          sendJson(res, status, {
            ok: false,
            harness,
            error: err.message || 'decision dispatch failed',
            exitCode: err.exitCode ?? 1,
            stdout: err.stdout || '',
            stderr: err.stderr || '',
          });
        }
        return;
      }

      if (req.method === 'POST' && pathname === '/_sidecar/get-conversation-metadata') {
        const body = await readJsonBody(req);
        const conversationId = String(body.conversationId || '').trim();
        if (!isValidConvId(conversationId)) {
          sendJson(res, 400, { ok: false, error: 'Invalid conversationId' });
          return;
        }
        try {
          const result = await execAgentApi(['get-conversation-metadata', conversationId]);
          sendJson(res, 200, result);
        } catch (err) {
          sendJson(res, 502, { ok: false, error: err.message });
        }
        return;
      }

      if (req.method === 'POST' && pathname === '/_sidecar/send-message') {
        const body = await readJsonBody(req);
        const conversationId = String(body.conversationId || '').trim();
        const message = String(body.message || '').trim();
        if (!isValidConvId(conversationId) || !message) {
          sendJson(res, 400, { ok: false, error: 'Invalid conversationId or message' });
          return;
        }
        const args = ['send-message'];
        if (typeof body.title === 'string' && body.title.trim()) {
          args.push('--title', body.title.trim());
        }
        args.push(conversationId, message);
        try {
          const result = await execAgentApi(args, { projectId: body.projectId });
          sendJson(res, 200, result);
        } catch (err) {
          sendJson(res, 502, { ok: false, error: err.message });
        }
        return;
      }

      sendJson(res, 404, { ok: false, error: 'Not found' });
    } catch (err) {
      sendJson(res, err.statusCode || 500, { ok: false, error: err.message || 'Internal error' });
    }
  };
}
