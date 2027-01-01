/**
 * HTTP Layer — Thin JSON API route handlers backed exclusively by `core/cli.py`
 * (SQLite WAL kernel), async `transport.mjs`, and `agentapi.mjs`.
 */

import { execAgentApi } from '../host/agentapi.mjs';
import {
  computeSnoozeUntilMs,
  formatDecisionMessage,
  isValidConvId,
  isValidInstanceName,
  isValidModel,
} from '../infra/runtime-utils.mjs';
import { dispatchDecision, normalizeHarnessId, resolveTransport } from '../infra/transport.mjs';
import { readJsonBody, sendJson } from './security.mjs';
import { createUpdateHandlers } from './update-handlers.mjs';

function formatLegacyPendingLine(dec) {
  const raw = typeof dec?.rawMarkdown === 'string' ? dec.rawMarkdown.trim() : '';
  if (raw) {
    const first = (raw.split(/\r?\n/)[0] || '').replace(/^\s*(?:[-*]|\d+[.)])\s+/, '').trim();
    if (first) return first;
  }
  const id = String(dec?.decisionId || '').trim();
  const title = String(dec?.title || '').trim();
  return id && title ? `${id}：${title}` : title || id;
}

export function createApiHandlers({
  devLeadHome,
  kernelClient,
  getPanelUrl,
  getUpdateMode,
  onBeforeRestart,
  restartDelayMs,
  supervised,
  broadcastStateChanged,
}) {
  const { handleUpdateStatus, handleUpdateApply } = createUpdateHandlers({
    devLeadHome,
    getUpdateMode,
    onBeforeRestart,
    restartDelayMs,
    supervised,
  });

  async function handleGetDecisions(_req, res, url) {
    const convId = url.searchParams.get('conversationId') || process.env.ANTIGRAVITY_CONVERSATION_ID || '';
    const incSn = url.searchParams.get('includeSnoozed') || '0';
    const incIf = url.searchParams.get('includeInFlight') || '0';
    const snapshot = await kernelClient.getDecisionsSnapshot({
      conversationId: convId,
      scope: url.searchParams.get('scope') || '',
      lead: url.searchParams.get('lead') || '',
      includeSnoozed: incSn === '1' || incSn === 'true',
      includeInFlight: incIf === '1' || incIf === 'true',
      panelUrl: getPanelUrl(),
    });
    sendJson(res, 200, snapshot);
  }

  async function handleGetOverview(_req, res, url) {
    const convId = url.searchParams.get('conversationId') || process.env.ANTIGRAVITY_CONVERSATION_ID || '';
    const snapshot = await kernelClient.getOverviewSnapshot({
      conversationId: convId,
      scope: url.searchParams.get('scope') || '',
      lead: url.searchParams.get('lead') || '',
    });
    sendJson(res, 200, snapshot);
  }

  async function handleGetState(_req, res, url) {
    const convId = url.searchParams.get('conversationId') || process.env.ANTIGRAVITY_CONVERSATION_ID || '';
    const requestedInstance = (url.searchParams.get('instance') || '').trim();
    const snapshot = await kernelClient.getDecisionsSnapshot({
      conversationId: convId,
      scope: 'all',
      includeSnoozed: true,
      includeInFlight: true,
      panelUrl: getPanelUrl(),
    });

    const instances = (snapshot.instances || []).map((inst) => ({
      name: inst.name,
      owner: inst.owner || '',
      harness: inst.harness || 'antigravity',
      header: inst.header || '',
      updatedAt: inst.updatedAt || '',
      scope: inst.scope || '',
      role: inst.role || 'lead',
      pendingCount: inst.pendingCount || 0,
      isBound: Boolean(convId && inst.owner === convId),
    }));

    let matched = null;
    let matchSource = null;
    if (requestedInstance && isValidInstanceName(requestedInstance)) {
      matched = instances.find((i) => i.name === requestedInstance) || null;
      if (matched) matchSource = 'explicit';
    }
    if (!matched && snapshot.currentLead) {
      matched = instances.find((i) => i.name === snapshot.currentLead) || null;
      if (matched) matchSource = snapshot.matchSource || 'owner';
    }

    let stateObj = null;
    if (matched) {
      const matchedDecisions = (snapshot.decisions || []).filter((d) => d.leadName === matched.name);
      const ov = await kernelClient.getOverviewSnapshot({ lead: matched.name });
      const matchedOv = (ov.instances || []).find((i) => i.name === matched.name) || null;
      stateObj = {
        name: matched.name,
        owner: matched.owner,
        harness: matched.harness,
        header: matched.header,
        updatedAt: matched.updatedAt,
        scope: matched.scope,
        role: matched.role,
        pendingDecisions: matchedDecisions.map(formatLegacyPendingLine),
        decisions: matchedDecisions,
        recentSummaries: matchedOv?.recentSummaries || [],
      };
    }

    sendJson(res, 200, {
      ok: true,
      conversationId: convId || null,
      devLeadHome,
      matchedInstance: matched ? matched.name : null,
      matchSource,
      instances,
      state: stateObj,
    });
  }

  async function handleUnsnoozeBody(body, res) {
    const all = body.all === true;
    const leadName = String(body.leadName || '').trim();
    const decisionId = String(body.decisionId || '').trim();
    const key = String(body.key || (leadName && decisionId ? `${leadName}::${decisionId}` : '')).trim();
    if (!all && !key) {
      sendJson(res, 400, { ok: false, error: 'Missing key or all=true' });
      return;
    }
    const result = await kernelClient.snoozeDecision({ lead: leadName, decisionId, key, unsnooze: true, all });
    broadcastStateChanged('unsnooze');
    sendJson(res, 200, { ok: true, restoredCount: result.restoredCount || 0 });
  }

  async function handleSnooze(req, res) {
    const body = await readJsonBody(req);
    if (body.unsnooze === true) return handleUnsnoozeBody(body, res);
    const leadName = String(body.leadName || '').trim();
    const decisionId = String(body.decisionId || '').trim();
    const key = String(body.key || (leadName && decisionId ? `${leadName}::${decisionId}` : '')).trim();
    if (!key) {
      sendJson(res, 400, { ok: false, error: 'Missing decision key or leadName/decisionId' });
      return;
    }
    const computedUntil = computeSnoozeUntilMs(body.duration, body.untilMs, Date.now());
    if (!computedUntil) {
      sendJson(res, 400, { ok: false, error: 'Invalid snooze duration (expected 15m, 1h, tomorrow, or future untilMs)' });
      return;
    }
    const result = await kernelClient.snoozeDecision({
      lead: leadName,
      decisionId,
      key,
      duration: typeof body.duration === 'string' ? body.duration : '',
      untilMs: typeof body.untilMs === 'number' ? body.untilMs : null,
    });
    broadcastStateChanged('snooze');
    sendJson(res, 200, { ok: true, key: result.key || key, untilMs: result.untilMs || computedUntil });
  }

  const handleUnsnooze = async (req, res) => handleUnsnoozeBody(await readJsonBody(req), res);

  async function handleClearPendingAck(req, res) {
    const body = await readJsonBody(req);
    const all = body.all === true;
    const leadName = String(body.leadName || '').trim();
    const decisionId = String(body.decisionId || '').trim();
    const key = String(body.key || (leadName && decisionId ? `${leadName}::${decisionId}` : '')).trim();
    if (!all && !key) {
      sendJson(res, 400, { ok: false, error: 'Missing key or all=true' });
      return;
    }
    const result = await kernelClient.clearPendingAck({ lead: leadName, decisionId, key, all });
    const clearedCount = result.clearedCount || 0;
    if (clearedCount > 0) broadcastStateChanged('ack_cleared');
    sendJson(res, 200, { ok: true, clearedCount });
  }

  async function handleDecisionSubmit(req, res) {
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
    let harness = normalizeHarnessId(body.harness, { devLeadHome, fallback: 'antigravity' });
    let ownerCwd = '';
    let hasLeadInDb = false;

    if (leadName) {
      if (!isValidInstanceName(leadName)) {
        sendJson(res, 400, { ok: false, error: 'Invalid leadName' });
        return;
      }
      const ownerMeta = await kernelClient.getOwner(leadName);
      if (ownerMeta) {
        hasLeadInDb = true;
        conversationId = ownerMeta.conversationId;
        if (ownerMeta.conversationId || !body.harness) {
          harness = normalizeHarnessId(ownerMeta.harness, { devLeadHome, fallback: 'antigravity' });
        }
        ownerCwd = ownerMeta.cwd;
      }
    }
    if (!conversationId) conversationId = String(body.conversationId || process.env.ANTIGRAVITY_CONVERSATION_ID || '').trim();
    const resolvedTransport = resolveTransport(harness, { devLeadHome });
    const requiresConvId = Boolean(resolvedTransport?.transportSpec?.requiresConversationId) || !leadName;
    if (requiresConvId && !isValidConvId(conversationId)) {
      sendJson(res, 400, { ok: false, error: 'Missing or invalid target conversationId' });
      return;
    }
    if (model && !isValidModel(model)) {
      sendJson(res, 400, { ok: false, error: 'Invalid model identifier' });
      return;
    }

    const finalMessage = selectedOption || note ? formatDecisionMessage({ decisionId, title, selectedOption, note }) : rawMessage;
    if (!finalMessage) {
      sendJson(res, 400, { ok: false, error: 'Decision message must not be empty' });
      return;
    }

    const requestId = typeof body.requestId === 'string' && body.requestId.trim() ? body.requestId.trim() : '';
    const expectedVersion =
      typeof body.expectedVersion === 'number' && Number.isInteger(body.expectedVersion)
        ? body.expectedVersion
        : null;
    const undoWindowMs =
      typeof body.undoWindowMs === 'number' && Number.isFinite(body.undoWindowMs) && body.undoWindowMs >= 0
        ? Math.round(body.undoWindowMs)
        : null;
    const resolve = body.resolve !== false;

    try {
      const dispatched = await dispatchDecision({
        devLeadHome, leadName, conversationId, harness, message: finalMessage, decisionId, title,
        selectedOption, note, requestId, expectedVersion, undoWindowMs, resolve, asUser, model,
        projectId: typeof body.projectId === 'string' && body.projectId.trim() ? body.projectId.trim() : '',
        cwd: ownerCwd, kernelClient,
      });
      let kernelMeta = dispatched.result || {};
      if (!dispatched.persistedByKernel && leadName && hasLeadInDb) {
        kernelMeta = await kernelClient.submitDecision({
          lead: leadName, decisionId, title, option: selectedOption, note, message: finalMessage,
          delivery: dispatched.delivery, owner: conversationId, harness: dispatched.harness,
          requestId, expectedVersion, undoWindowMs, enqueueInbox: false, resolve,
        });
      }
      if (leadName) broadcastStateChanged('decide');
      sendJson(res, 200, {
        ok: true,
        idempotent: Boolean(kernelMeta?.idempotent),
        conversationId,
        leadName: leadName || null,
        decisionId: decisionId || null,
        deliveryId: kernelMeta?.deliveryId || null,
        requestId: kernelMeta?.requestId || requestId || null,
        version: kernelMeta?.version ?? null,
        status: kernelMeta?.status || (resolve ? 'resolved' : 'pending'),
        deliveryState: kernelMeta?.deliveryState || (dispatched.delivery === 'inbox_queued' ? 'queued' : 'applied'),
        undoUntilMs: kernelMeta?.undoUntilMs ?? null,
        task: kernelMeta?.task || null,
        message: finalMessage,
        asUser,
        harness: dispatched.harness,
        delivery: dispatched.delivery,
        projectId: dispatched.projectId || null,
        result: dispatched.result,
      });
    } catch (err) {
      const status = err.statusCode && Number.isInteger(err.statusCode) ? err.statusCode : 502;
      sendJson(res, status, {
        ok: false,
        errorCode: err.errorCode || err.code || '',
        harness,
        error: err.message || 'decision dispatch failed',
        exitCode: err.exitCode ?? 1,
        stdout: err.stdout || '',
        stderr: err.stderr || '',
      });
    }
  }

  async function handleDecisionUndo(req, res) {
    const body = await readJsonBody(req);
    const deliveryId = String(body.deliveryId || '').trim();
    const leadName = String(body.leadName || '').trim();
    const decisionId = String(body.decisionId || '').trim();
    const key = String(body.key || (leadName && decisionId ? `${leadName}::${decisionId}` : '')).trim();
    const reason = String(body.reason || '').trim();
    if (!deliveryId && !key) {
      sendJson(res, 400, { ok: false, errorCode: 'INVALID_ARGS', error: 'Missing deliveryId or decision key' });
      return;
    }
    try {
      const result = await kernelClient.undoDecision({ deliveryId, lead: leadName, decisionId, key, reason });
      broadcastStateChanged('decision_undo');
      sendJson(res, 200, {
        ok: true,
        alreadyUndone: Boolean(result.alreadyUndone),
        delivery: result.delivery || null,
        decision: result.decision || null,
        task: result.task || null,
      });
    } catch (err) {
      const status = err.statusCode && Number.isInteger(err.statusCode) ? err.statusCode : 500;
      sendJson(res, status, {
        ok: false,
        errorCode: err.errorCode || err.code || '',
        error: err.message || 'decision undo failed',
      });
    }
  }

  async function handleSidecarMetadata(req, res) {
    const body = await readJsonBody(req);
    const conversationId = String(body.conversationId || '').trim();
    if (!isValidConvId(conversationId)) { sendJson(res, 400, { ok: false, error: 'Invalid conversationId' }); return; }
    try { sendJson(res, 200, await execAgentApi(['get-conversation-metadata', conversationId])); }
    catch (err) { sendJson(res, 502, { ok: false, error: err.message }); }
  }

  async function handleSidecarSendMessage(req, res) {
    const body = await readJsonBody(req);
    const conversationId = String(body.conversationId || '').trim();
    const message = String(body.message || '').trim();
    if (!isValidConvId(conversationId) || !message) { sendJson(res, 400, { ok: false, error: 'Invalid conversationId or message' }); return; }
    const args = ['send-message'];
    if (typeof body.title === 'string' && body.title.trim()) args.push('--title', body.title.trim());
    args.push(conversationId, message);
    try { sendJson(res, 200, await execAgentApi(args, { projectId: body.projectId })); }
    catch (err) { sendJson(res, 502, { ok: false, error: err.message }); }
  }

  return {
    handleUpdateStatus, handleUpdateApply, handleGetDecisions, handleGetOverview, handleGetState,
    handleSnooze, handleUnsnooze, handleClearPendingAck, handleDecisionSubmit, handleDecisionUndo,
    handleSidecarMetadata, handleSidecarSendMessage,
  };
}
