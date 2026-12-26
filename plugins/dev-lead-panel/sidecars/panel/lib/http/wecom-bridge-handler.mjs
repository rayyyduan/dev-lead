/**
 * HTTP Layer — WeCom inbound bridge endpoint (`POST /_sidecar/wecom/inbound`).
 *
 * Security & Concurrency:
 * - Loopback-only (`127.0.0.1` / `::1` / `::ffff:127.0.0.1`), Fail-Closed
 * - Independent `Authorization: Bearer <bridgeToken>` (constant-time comparison;
 *   isolated from `ANTIGRAVITY_SIDECAR_UI_TOKEN`)
 * - Bounded TTL `msg_id` idempotency deduplication
 * - Per-conversation FIFO serial queue (captures `transcript.jsonl` byte offset
 *   inside the worker right before `agentapi --as-user` injection)
 * - Immediately replies `202 Accepted` and executes inject -> watch -> format -> push asynchronously
 */

import { sendMessageAsUser } from '../infra/agentapi.mjs';
import { getConversationState } from '../infra/conversation-service.mjs';
import { isValidConvId, isValidInstanceName } from '../infra/runtime-utils.mjs';
import {
  getTranscriptOffset,
  resolveTranscriptPath,
  waitForTranscriptReply,
} from '../infra/transcript-watcher.mjs';
import { redactSecret, sendWecomMarkdownReport } from '../infra/wecom-ipc-client.mjs';
import { DEFAULT_MAX_REPLY_BYTES, formatWecomReply } from '../infra/wecom-reply-format.mjs';
import { readJsonBody, safeTokenEqual, sendJson } from './security.mjs';

const DEFAULT_META_LEAD_NAME = '大总管';
const DEFAULT_DEDUPE_TTL_MS = 10 * 60_000;
const DEFAULT_DEDUPE_MAX_ENTRIES = 500;
const DEFAULT_WATCH_TIMEOUT_MS = 120_000;
const LOOPBACK_REMOTE_ADDRS = new Set(['127.0.0.1', '::1', '::ffff:127.0.0.1']);

export function isLoopbackRemoteAddress(addr) {
  if (typeof addr !== 'string') return false;
  return LOOPBACK_REMOTE_ADDRS.has(addr.trim().toLowerCase());
}

export function extractBearerToken(authHeader) {
  if (typeof authHeader !== 'string') return '';
  const match = /^Bearer\s+(\S+)$/i.exec(authHeader.trim());
  return match ? match[1] : '';
}

function createBoundedDedupeCache({ ttlMs = DEFAULT_DEDUPE_TTL_MS, maxEntries = DEFAULT_DEDUPE_MAX_ENTRIES, nowFn = () => Date.now() } = {}) {
  const entries = new Map();

  function prune(now) {
    for (const [key, exp] of entries) {
      if (exp <= now) entries.delete(key);
    }
  }

  return {
    tryAcquire(msgId) {
      if (!msgId) return true;
      const now = nowFn();
      prune(now);
      const existing = entries.get(msgId);
      if (existing && existing > now) return false;
      if (entries.size >= maxEntries) {
        const oldestKey = entries.keys().next().value;
        if (oldestKey !== undefined) entries.delete(oldestKey);
      }
      entries.set(msgId, now + ttlMs);
      return true;
    },
    release(msgId) {
      if (msgId) entries.delete(msgId);
    },
  };
}

async function resolveTargetSession({ requestedLead, kernelClient, env }) {
  const explicitLead = requestedLead || String(env?.DEV_LEAD_WECOM_TARGET_LEAD || '').trim();
  if (explicitLead) {
    if (!isValidInstanceName(explicitLead)) return null;
    const owner = await kernelClient?.getOwner?.(explicitLead);
    if (owner && isValidConvId(owner.conversationId)) {
      return { leadName: owner.leadName || explicitLead, conversationId: owner.conversationId };
    }
    return null;
  }

  const listRes = await kernelClient?.listInstances?.();
  const instances = Array.isArray(listRes?.instances) ? listRes.instances : [];

  const exactMeta = instances.find(
    (inst) => inst?.name === DEFAULT_META_LEAD_NAME && isValidConvId(String(inst?.owner_session || '').trim()),
  );
  if (exactMeta) {
    return { leadName: exactMeta.name, conversationId: String(exactMeta.owner_session).trim() };
  }

  const metaCandidates = instances
    .filter((inst) => String(inst?.role || '').toLowerCase() === 'meta' && isValidConvId(String(inst?.owner_session || '').trim()))
    .sort((a, b) => Number(b?.owner_updated_at_ms || 0) - Number(a?.owner_updated_at_ms || 0));
  if (metaCandidates.length > 0) {
    return {
      leadName: metaCandidates[0].name,
      conversationId: String(metaCandidates[0].owner_session).trim(),
    };
  }

  // Fallback to direct getOwner lookup if listInstances returned empty or was stubbed.
  const fallbackOwner = await kernelClient?.getOwner?.(DEFAULT_META_LEAD_NAME);
  if (fallbackOwner && isValidConvId(fallbackOwner.conversationId)) {
    return { leadName: fallbackOwner.leadName || DEFAULT_META_LEAD_NAME, conversationId: fallbackOwner.conversationId };
  }
  return null;
}

export function createWecomBridgeHandler({
  bridgeToken = '',
  kernelClient = null,
  env = process.env,
  appDataDirs,
  wecomConfigPath = '',
  watchTimeoutMs = DEFAULT_WATCH_TIMEOUT_MS,
  pollIntervalMs,
  settleMs,
  idleGraceMs,
  maxReplyBytes = DEFAULT_MAX_REPLY_BYTES,
  dedupeTtlMs = DEFAULT_DEDUPE_TTL_MS,
  dedupeMaxEntries = DEFAULT_DEDUPE_MAX_ENTRIES,
  sendMessageAsUserFn = sendMessageAsUser,
  getConversationFn = getConversationState,
  resolveTranscriptPathFn = resolveTranscriptPath,
  getTranscriptOffsetFn = getTranscriptOffset,
  waitForTranscriptReplyFn = waitForTranscriptReply,
  sendReportFn = sendWecomMarkdownReport,
  nowFn = () => Date.now(),
  onLogError = (msg) => console.error(`[dev-lead-panel:wecom-bridge] ${msg}`),
} = {}) {
  const dedupe = createBoundedDedupeCache({ ttlMs: dedupeTtlMs, maxEntries: dedupeMaxEntries, nowFn });
  const queuesByConv = new Map();
  const abortController = new AbortController();
  let activeJobs = 0;

  async function safePushReport({ markdown, dedupeKey }) {
    try {
      await sendReportFn({
        markdown,
        source: 'dev-lead-bridge',
        dedupeKey,
        configPath: wecomConfigPath,
        env,
      });
    } catch (err) {
      onLogError(`push to wb-wecom failed: ${err?.message || 'unknown error'}`);
    }
  }

  async function runTurnJob({ leadName, conversationId, text, msgId }) {
    if (abortController.signal.aborted) return;
    const dedupeKey = msgId ? `wecom-bridge:${msgId}` : '';
    const transcriptPath = resolveTranscriptPathFn(conversationId, { appDataDirs });
    const startOffset = getTranscriptOffsetFn(transcriptPath);

    try {
      await sendMessageAsUserFn(conversationId, text, { env, fallbackProjectId: '' });
    } catch (err) {
      let rawReason = String(err?.message || 'agentapi inject failed');
      rawReason = redactSecret(rawReason, env?.ANTIGRAVITY_CSRF_TOKEN);
      rawReason = redactSecret(rawReason, bridgeToken);
      const reason = rawReason.slice(0, 180);
      onLogError(`inject failed for ${leadName}: ${reason}`);
      await safePushReport({
        markdown: `⚠️ 消息投递到「${leadName}」失败：${reason}`,
        dedupeKey: dedupeKey ? `${dedupeKey}:err` : '',
      });
      return;
    }

    const result = await waitForTranscriptReplyFn({
      transcriptPath,
      conversationId,
      startOffset,
      getConversationFn: (sid, opts) => getConversationFn(sid, { env, ...opts }),
      timeoutMs: watchTimeoutMs,
      pollIntervalMs,
      settleMs,
      idleGraceMs,
      signal: abortController.signal,
      nowFn,
    });

    if (result?.aborted) return;

    if (result?.ok && result.reply) {
      const markdown = formatWecomReply(result.reply, { maxBytes: maxReplyBytes });
      if (markdown) {
        await safePushReport({ markdown, dedupeKey });
        return;
      }
    }

    if (result?.timedOut) {
      const partial = result.reply ? formatWecomReply(result.reply, { maxBytes: Math.max(400, maxReplyBytes - 160) }) : '';
      const sec = Math.max(1, Math.round(watchTimeoutMs / 1000));
      const notice = partial
        ? `${partial}\n\n⏱️「${leadName}」仍在处理中（已等待 ${sec}s），后续结果将在桌面端或企微通知补发。`
        : `⏱️「${leadName}」仍在处理中（已等待 ${sec}s），请稍后在桌面端或企微通知查看结果。`;
      await safePushReport({ markdown: notice, dedupeKey: dedupeKey ? `${dedupeKey}:timeout` : '' });
      return;
    }

    await safePushReport({
      markdown: `⚠️「${leadName}」本轮未返回文本回复，请在桌面端确认会话状态。`,
      dedupeKey: dedupeKey ? `${dedupeKey}:empty` : '',
    });
  }

  function enqueueJob(job) {
    activeJobs += 1;
    const prev = queuesByConv.get(job.conversationId) || Promise.resolve();
    const next = prev
      .catch(() => {})
      .then(() => runTurnJob(job))
      .catch((err) => {
        onLogError(`unexpected job error: ${err?.message || 'unknown error'}`);
      })
      .finally(() => {
        activeJobs = Math.max(0, activeJobs - 1);
        if (queuesByConv.get(job.conversationId) === next) {
          queuesByConv.delete(job.conversationId);
        }
      });
    queuesByConv.set(job.conversationId, next);
    return next;
  }

  async function handleInbound(req, res) {
    if (!isLoopbackRemoteAddress(req.socket?.remoteAddress)) {
      sendJson(res, 403, { ok: false, error: 'forbidden: loopback only' });
      return;
    }
    if (!bridgeToken) {
      sendJson(res, 503, { ok: false, error: 'wecom bridge unavailable' });
      return;
    }
    const providedToken = extractBearerToken(req.headers?.authorization);
    if (!providedToken || !safeTokenEqual(bridgeToken, providedToken)) {
      sendJson(res, 401, { ok: false, error: 'unauthorized' });
      return;
    }

    const body = await readJsonBody(req);
    const text = typeof body.text === 'string' ? body.text.trim() : '';
    if (!text) {
      sendJson(res, 400, { ok: false, error: 'text is required' });
      return;
    }
    const requestedLead = typeof body.lead === 'string' ? body.lead.trim() : '';
    if (requestedLead && !isValidInstanceName(requestedLead)) {
      sendJson(res, 400, { ok: false, error: 'invalid lead name' });
      return;
    }

    const msgId = typeof body.msg_id === 'string' ? body.msg_id.trim() : '';
    if (msgId && !dedupe.tryAcquire(msgId)) {
      sendJson(res, 202, { ok: true, accepted: true, deduped: true, msg_id: msgId });
      return;
    }

    let target;
    try {
      target = await resolveTargetSession({ requestedLead, kernelClient, env });
    } catch (err) {
      dedupe.release(msgId);
      sendJson(res, 502, { ok: false, error: err?.message || 'failed to resolve target lead' });
      return;
    }

    if (!target) {
      dedupe.release(msgId);
      sendJson(res, 404, { ok: false, error: 'no active meta lead session found' });
      return;
    }

    enqueueJob({
      leadName: target.leadName,
      conversationId: target.conversationId,
      text,
      msgId,
      fromUserId: typeof body.from_userid === 'string' ? body.from_userid.trim() : '',
      timestampMs: Number.isFinite(Number(body.timestamp_ms)) ? Number(body.timestamp_ms) : nowFn(),
      source: typeof body.source === 'string' && body.source.trim() ? body.source.trim() : 'wecom',
    });

    sendJson(res, 202, {
      ok: true,
      accepted: true,
      deduped: false,
      msg_id: msgId,
      lead: target.leadName,
      conversationId: target.conversationId,
    });
  }

  return {
    handleInbound,
    hasActiveJobs: () => activeJobs > 0,
    close: () => {
      if (!abortController.signal.aborted) abortController.abort();
    },
    waitForIdle: async () => {
      while (queuesByConv.size > 0) {
        await Promise.allSettled([...queuesByConv.values()]);
      }
    },
  };
}
