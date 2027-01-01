/**
 * Mobile 4-Zone Minimal Decision Console (PWA) — Pure layout/zone data helpers
 * and weak-network idempotent retry logic. Zero DOM dependencies.
 */

import { formatElapsedCompact } from './format.js';

export const MOBILE_BREAKPOINT_PX = 720;

export function resolveLayoutMode({
  queryView = '',
  userPreference = '',
  viewportWidth = 1440,
  isInHost = false,
} = {}) {
  const q = String(queryView || '').trim().toLowerCase();
  if (q === 'mobile') return 'mobile';
  if (q === 'desktop') return 'desktop';

  const pref = String(userPreference || '').trim().toLowerCase();
  if (pref === 'mobile') return 'mobile';
  if (pref === 'desktop') return 'desktop';

  if (!isInHost && Number(viewportWidth) > 0 && Number(viewportWidth) < MOBILE_BREAKPOINT_PX) {
    return 'mobile';
  }
  return 'desktop';
}

export function extractMobileBriefLines(item, maxLines = 3) {
  if (!item || typeof item !== 'object') return [];
  const raw = Array.isArray(item.bodyLines) && item.bodyLines.length > 0
    ? item.bodyLines
    : typeof item.body === 'string'
      ? item.body.split(/\r?\n/)
      : [];
  return raw
    .map((line) => String(line || '').replace(/^\s*[-*•]\s*/, '').trim())
    .filter(Boolean)
    .slice(0, Math.max(1, Number(maxLines) || 3));
}

export function findRecommendedOption(item) {
  const opts = Array.isArray(item?.options) ? item.options : [];
  return opts.find((opt) => opt && typeof opt === 'object' && opt.recommended) || null;
}

export function formatDeliveryStateMeta(rawState) {
  const s = String(rawState || 'queued').trim().toLowerCase();
  if (s === 'queued') return { state: 'queued', label: '已入队 · queued', tone: 'queued', canUndo: true };
  if (s === 'claimed') return { state: 'claimed', label: '已领取 · claimed', tone: 'claimed', canUndo: true };
  if (s === 'executing') return { state: 'executing', label: '执行中 · executing', tone: 'claimed', canUndo: false };
  if (s === 'applied') return { state: 'applied', label: '已生效 · applied', tone: 'applied', canUndo: false };
  if (s === 'failed') return { state: 'failed', label: '投递失败 · failed', tone: 'failed', canUndo: false };
  if (s === 'undone') return { state: 'undone', label: '已撤回 · undone', tone: 'undone', canUndo: false };
  return { state: s || 'queued', label: s || 'queued', tone: 'queued', canUndo: false };
}

export function formatVerificationBadge(level) {
  const norm = String(level || 'UNVERIFIED').trim().toUpperCase();
  if (norm === 'RUNTIME_VERIFIED' || norm === 'ACCEPTED') return { level: norm, label: norm, cls: 'is-ready' };
  if (norm === 'TEST_VERIFIED') return { level: norm, label: norm, cls: 'is-warn' };
  return { level: norm || 'UNVERIFIED', label: norm || 'UNVERIFIED', cls: 'is-muted' };
}

export function makeIdempotentRequestId() {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return `req-${crypto.randomUUID()}`;
  }
  return `req-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

export async function submitWithIdempotentRetry(
  submitFn,
  entry,
  { maxAttempts = 3, retryDelayMs = 350, sleepFn = null, onAttempt = null } = {},
) {
  const target = { ...entry };
  if (!target.requestId) target.requestId = makeIdempotentRequestId();
  const attempts = Math.max(1, Number(maxAttempts) || 1);
  const sleep = typeof sleepFn === 'function' ? sleepFn : (ms) => new Promise((r) => setTimeout(r, ms));
  let lastError = null;

  for (let attempt = 1; attempt <= attempts; attempt += 1) {
    if (typeof onAttempt === 'function') onAttempt(attempt, attempts, target.requestId);
    try {
      const res = await submitFn(target);
      return { ok: true, attempt, requestId: target.requestId, response: res };
    } catch (err) {
      lastError = err;
      const status = Number(err?.status || 0);
      if (status >= 400 && status < 500 && status !== 408 && status !== 429) {
        throw err;
      }
      if (attempt < attempts) {
        await sleep(Math.max(0, Number(retryDelayMs) || 0) * attempt);
      }
    }
  }
  throw lastError || new Error('decision submit failed');
}

export function collectMobileFourZones({
  decisions = [],
  overviewData = null,
  receipts = [],
  inFlightItems = [],
  nowMs = Date.now(),
} = {}) {
  const receiptByKey = new Map();
  for (const r of receipts) {
    if (r && r.key) receiptByKey.set(r.key, r);
  }
  for (const item of inFlightItems || []) {
    if (!item?.key || receiptByKey.has(item.key)) continue;
    receiptByKey.set(item.key, {
      key: item.key,
      item: { key: item.key, leadName: item.leadName, decisionId: item.decisionId, title: item.title },
      selectedOption: item.selectedOption || '',
      deliveryId: item.deliveryId || '',
      requestId: item.requestId || '',
      deliveryState: item.deliveryState || (item.delivery === 'inbox_queued' ? 'queued' : 'applied'),
      undoUntilMs: Number(item.undoUntilMs || 0),
      updatedAtMs: Number(item.sentAtMs || nowMs),
    });
  }

  const activeReceipts = [...receiptByKey.values()]
    .filter((r) => r.deliveryState !== 'undone')
    .sort((a, b) => (b.updatedAtMs || 0) - (a.updatedAtMs || 0));

  const decisionsWaiting = (decisions || []).filter((d) => {
    const r = receiptByKey.get(d.key);
    return !r || r.deliveryState === 'undone';
  });

  const exceptions = [];
  const awaitingReview = [];
  const allTasksByInstance = [];
  const tasksById = new Map();
  const childrenById = new Map();
  let totalActiveTasks = 0;

  for (const inst of Array.isArray(overviewData?.instances) ? overviewData.instances : []) {
    const tasks = Array.isArray(inst?.inProgress) ? inst.inProgress : [];
    totalActiveTasks += tasks.length;
    const fullTasks = Array.isArray(inst?.tasks) && inst.tasks.length > 0 ? inst.tasks : tasks;
    for (const ft of fullTasks) {
      const tid = String(ft?.id || ft?.taskId || '').trim();
      if (!tid) continue;
      tasksById.set(tid, { ...ft, id: tid, leadName: ft.leadName || inst.name });
    }
    const rootTasks = tasks.filter((t) => !t?.parentId);
    allTasksByInstance.push({
      leadName: inst.name,
      role: inst.role || 'lead',
      tasks: rootTasks.length > 0 ? rootTasks : tasks,
      allTasks: tasks,
      count: tasks.length,
    });

    for (const task of tasks) {
      const sig = task.signals && typeof task.signals === 'object' ? task.signals : {};
      const obs = String(sig.runHealth || task.runHealth || task.healthObservation || '').toLowerCase();
      const healthSt = String(task.healthStatus || '').toLowerCase();
      const latestRunSt = String(sig.latestRunStatus || '').toLowerCase();
      const consecErr = Number(sig.consecutiveErrors ?? task.consecutiveErrors ?? 0);
      const isStalled = Boolean(sig.isStalled || task.isStalled || healthSt === 'stalled');
      const hasFreshSummary = Boolean(sig.hasFreshSummary || task.hasFreshSummary || healthSt === 'ready_to_collect');
      const enriched = { ...task, leadName: inst.name };

      if (latestRunSt === 'failed' || consecErr >= 2 || obs === 'overdue' || obs === 'unreachable' || isStalled) {
        let reason = String(task.lastError || '').trim();
        if (!reason) {
          if (latestRunSt === 'failed') reason = '任务执行失败，需排查日志';
          else if (obs === 'unreachable') reason = '连续出错且无法触达子代理';
          else if (consecErr >= 2) reason = `已连续失败 ${consecErr} 次，建议换思路排查`;
          else {
            const elapsed = formatElapsedCompact(task.elapsedMs);
            reason = elapsed ? `已运行 ${elapsed} 无进展，疑似停滞` : '超过预期检查点仍无进展';
          }
        }
        exceptions.push({
          ...enriched,
          exceptionKind: (latestRunSt === 'failed' || consecErr >= 2) ? 'failed' : (obs === 'unreachable' ? 'unreachable' : 'overdue'),
          exceptionReason: reason,
        });
      } else if (hasFreshSummary || (latestRunSt === 'succeeded' && String(task.verificationLevel || '').toUpperCase() !== 'ACCEPTED')) {
        const readyFile = sig.readySummaryFile || task.readySummaryFile || '';
        const reportFile = readyFile
          ? readyFile.replace(/\.summary\.md$/i, '.md')
          : (task.summaryPath || '');
        awaitingReview.push({
          ...enriched,
          verificationBadge: formatVerificationBadge(task.verificationLevel),
          previewSummaryFile: readyFile || task.summaryPath || '',
          previewReportFile: reportFile,
        });
      }
    }
  }

  for (const node of tasksById.values()) {
    const pid = String(node.parentId || '').trim();
    if (pid && pid !== node.id && tasksById.has(pid)) {
      if (!childrenById.has(pid)) childrenById.set(pid, []);
      childrenById.get(pid).push(node);
    }
  }
  for (const [pid, kids] of childrenById.entries()) {
    kids.sort((a, b) => (Number(a.sortOrder || 0) - Number(b.sortOrder || 0)) || String(a.id).localeCompare(String(b.id)));
    childrenById.set(pid, kids);
  }

  return {
    decisionsWaiting,
    receipts: activeReceipts,
    exceptions,
    awaitingReview,
    allTasksByInstance,
    totalActiveTasks,
    tasksById,
    childrenById,
  };
}
