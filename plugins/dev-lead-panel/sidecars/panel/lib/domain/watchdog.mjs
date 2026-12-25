/**
 * Domain Layer — Task anti-loss Watchdog & three-way health reconciliation engine.
 *
 * Pure domain logic reconciling `## 进行中` tasks from state.md against
 * `reports/*.summary.md` on disk and elapsed runtime (`started:` or `stateMtimeMs`).
 * Zero external dependencies — Node.js standard library ESM only.
 */

import { existsSync, readdirSync, statSync } from 'node:fs';
import { basename, join } from 'node:path';
import { extractDependsOn, parseSinceTimestamp } from './parser.mjs';

export const DEFAULT_STALL_MINUTES = 25;
export const DEFAULT_STALL_THRESHOLD_MS = DEFAULT_STALL_MINUTES * 60 * 1000;
export const DEFAULT_ORPHAN_WINDOW_MS = 24 * 60 * 60 * 1000;

const STARTED_TOKEN_RE =
  /`?\bstarted\s*[:：]\s*(\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?|\d{2}-\d{2}\s+\d{2}:\d{2})`?/i;
const SUMMARY_PATH_RE = /(?:^|[\s(`"'[：:/])(reports\/[^\s)`"'<>|，。；;\\]+?\.summary\.md)/;
const AGENT_TOKEN_RE = /\bagent=([A-Za-z0-9._/-]+)/i;
const QUEUED_MARKER_RE = /(?:排期中|待启动|\bqueued\b)/i;
const EXEC_PARENT_RE = /^((?:T|P|D)\d+)-\d+$/i;
const EXEC_ID_RE = /\b((?:T|P|D)\d+-\d+)\b/gi;
const TASK_ID_RE = /\b((?:T|P|D)\d+(?:-\d+)?)\b/gi;

/**
 * Resolve stall threshold in milliseconds.
 * Precedence: explicit positive overrideMs > env DEV_LEAD_STALL_MINUTES > DEFAULT_STALL_THRESHOLD_MS.
 */
export function resolveStallThresholdMs(overrideMs, env = process.env) {
  if (typeof overrideMs === 'number' && Number.isFinite(overrideMs) && overrideMs > 0) {
    return Math.round(overrideMs);
  }
  const rawEnv = typeof env?.DEV_LEAD_STALL_MINUTES === 'string' ? env.DEV_LEAD_STALL_MINUTES.trim() : '';
  if (rawEnv) {
    const minutes = Number(rawEnv);
    if (Number.isFinite(minutes) && minutes > 0) {
      return Math.round(minutes * 60 * 1000);
    }
  }
  return DEFAULT_STALL_THRESHOLD_MS;
}

/**
 * Parse optional `started:YYYY-MM-DD HH:MM` or `started:MM-DD HH:MM` token from task text.
 * Reuses `parseSinceTimestamp` from parser.mjs for consistent local/ISO/short timestamp handling.
 */
export function parseStartedMs(rawText, nowMs = Date.now()) {
  if (typeof rawText !== 'string' || !rawText.trim()) return null;
  const match = STARTED_TOKEN_RE.exec(rawText);
  if (!match) return null;
  return parseSinceTimestamp(match[1], nowMs);
}

function normalizeSummaryFilename(rawFile) {
  if (typeof rawFile !== 'string') return null;
  const trimmed = rawFile.trim();
  if (!trimmed || trimmed.includes('..')) return null;
  const file = basename(trimmed);
  if (!file || file.startsWith('.') || !file.endsWith('.summary.md')) return null;
  const baseId = file.slice(0, -'.summary.md'.length);
  if (!baseId) return null;
  return {
    file,
    relPath: `reports/${file}`,
    baseId,
  };
}

function scanSummaryFilesFromDisk(instDir) {
  if (typeof instDir !== 'string' || !instDir.trim()) return [];
  const reportsDir = join(instDir, 'reports');
  if (!existsSync(reportsDir)) return [];
  try {
    return readdirSync(reportsDir)
      .filter((f) => f.endsWith('.summary.md') && !f.startsWith('.'))
      .map((file) => {
        let mtimeMs = null;
        try {
          const st = statSync(join(reportsDir, file));
          if (st.isFile()) mtimeMs = st.mtimeMs;
        } catch {
          mtimeMs = null;
        }
        return { file, mtimeMs };
      });
  } catch {
    return [];
  }
}

function normalizeSummaryList(summaryFiles, instDir) {
  const source = summaryFiles === undefined ? scanSummaryFilesFromDisk(instDir) : summaryFiles;
  if (!Array.isArray(source)) return [];

  const normalized = [];
  const seen = new Set();

  for (const item of source) {
    let rawFile = '';
    let mtimeMs = null;

    if (typeof item === 'string') {
      rawFile = item;
    } else if (item && typeof item === 'object') {
      rawFile = item.file || item.name || item.relPath || item.path || '';
      if (typeof item.mtimeMs === 'number' && Number.isFinite(item.mtimeMs)) {
        mtimeMs = item.mtimeMs;
      }
    }

    const parsed = normalizeSummaryFilename(rawFile);
    if (!parsed) continue;
    const dedupKey = parsed.file.toLowerCase();
    if (seen.has(dedupKey)) continue;
    seen.add(dedupKey);

    if (mtimeMs === null && typeof instDir === 'string' && instDir.trim()) {
      try {
        const candidate = join(instDir, 'reports', parsed.file);
        if (existsSync(candidate)) {
          const st = statSync(candidate);
          if (st.isFile()) mtimeMs = st.mtimeMs;
        }
      } catch {
        // Pure/non-existent instDir is allowed; leave mtimeMs null.
      }
    }

    normalized.push({
      file: parsed.file,
      relPath: parsed.relPath,
      baseId: parsed.baseId,
      mtimeMs,
    });
  }

  return normalized;
}

function extractTaskRawText(task) {
  if (!task || typeof task !== 'object') return String(task || '');
  if (typeof task.raw === 'string' && task.raw.trim()) return task.raw;
  const parts = [];
  if (typeof task.title === 'string' && task.title.trim()) parts.push(task.title.trim());
  if (Array.isArray(task.sublines)) {
    for (const sub of task.sublines) {
      if (typeof sub === 'string' && sub.trim()) parts.push(sub.trim());
    }
  }
  return parts.join('\n');
}

function extractExplicitSummaryPath(task, rawText) {
  if (typeof task?.summaryPath === 'string' && task.summaryPath.trim() && !task.summaryPath.includes('..')) {
    return task.summaryPath.trim();
  }
  const match = SUMMARY_PATH_RE.exec(rawText);
  if (match && !match[1].includes('..')) {
    return match[1];
  }
  return null;
}

function extractRegexMatches(re, text) {
  const results = [];
  if (!text) return results;
  re.lastIndex = 0;
  let m;
  while ((m = re.exec(text)) !== null) {
    results.push(m[1]);
  }
  return results;
}

function matchSummaryForTask(task, rawText, explicitSummaryPath, summaryIndex) {
  const { byFileExact, byFileLower, byBaseIdLower } = summaryIndex;

  // 1. Authoritative explicit summaryPath (never fall back to unrelated IDs mentioned in prose)
  if (explicitSummaryPath) {
    const parsed = normalizeSummaryFilename(explicitSummaryPath);
    if (!parsed) return null;
    return byFileExact.get(parsed.file) || byFileLower.get(parsed.file.toLowerCase()) || null;
  }

  // 2. Task / execution ID matching
  const rawTaskId = typeof task?.taskId === 'string' && task.taskId.trim()
    ? task.taskId.trim()
    : typeof task?.id === 'string' && task.id.trim()
      ? task.id.trim()
      : null;

  if (rawTaskId) {
    const direct = byBaseIdLower.get(rawTaskId.toLowerCase());
    if (direct) return direct;

    // If taskId is a parent task ID (e.g. "T4", no hyphen), allow matching child execution IDs
    // belonging to that parent (e.g. "T4-1") mentioned inside the same block.
    if (!rawTaskId.includes('-')) {
      const prefixLower = `${rawTaskId.toLowerCase()}-`;
      for (const execId of extractRegexMatches(EXEC_ID_RE, rawText)) {
        if (execId.toLowerCase().startsWith(prefixLower)) {
          const childMatch = byBaseIdLower.get(execId.toLowerCase());
          if (childMatch) return childMatch;
        }
      }
    }
    return null;
  }

  // 3. No explicit summaryPath and no leading taskId: scan rawText preferring execution IDs (T4-1) then task IDs (T4)
  for (const execId of extractRegexMatches(EXEC_ID_RE, rawText)) {
    const hit = byBaseIdLower.get(execId.toLowerCase());
    if (hit) return hit;
  }
  for (const candId of extractRegexMatches(TASK_ID_RE, rawText)) {
    const hit = byBaseIdLower.get(candId.toLowerCase());
    if (hit) return hit;
  }
  return null;
}

function buildKnownDoneSet(knownDoneIds) {
  const doneLower = new Set();
  if (!knownDoneIds) return doneLower;
  const iter = typeof knownDoneIds[Symbol.iterator] === 'function' ? knownDoneIds : [];
  for (const item of iter) {
    if (typeof item !== 'string') continue;
    const trimmed = item.trim();
    if (!trimmed) continue;
    doneLower.add(trimmed.toLowerCase());
    const base = basename(trimmed);
    doneLower.add(base.toLowerCase());
    if (base.endsWith('.summary.md')) {
      const id = base.slice(0, -'.summary.md'.length);
      if (id) doneLower.add(id.toLowerCase());
    }
  }
  return doneLower;
}

function addIdAndParent(targetSet, rawId) {
  if (typeof rawId !== 'string') return;
  const trimmed = rawId.trim();
  if (!trimmed) return;
  targetSet.add(trimmed.toLowerCase());
  const parentMatch = EXEC_PARENT_RE.exec(trimmed);
  if (parentMatch) {
    targetSet.add(parentMatch[1].toLowerCase());
  }
}

function normalizeDepList(taskObj, rawText) {
  if (Array.isArray(taskObj?.dependsOn)) {
    const deps = [];
    const seen = new Set();
    for (const dep of taskObj.dependsOn) {
      if (typeof dep !== 'string') continue;
      const trimmed = dep.trim();
      if (!trimmed) continue;
      const normalized = /^d-[0-9a-f]{6}$/i.test(trimmed)
        ? `D-${trimmed.slice(2).toLowerCase()}`
        : trimmed.toUpperCase();
      const key = normalized.toLowerCase();
      if (!seen.has(key)) {
        seen.add(key);
        deps.push(normalized);
      }
    }
    return deps;
  }
  return extractDependsOn(rawText);
}

function buildActiveIdsExcluding(preparedTasks, selfIndex, pendingDecisionSet) {
  const active = new Set(pendingDecisionSet);
  for (let j = 0; j < preparedTasks.length; j += 1) {
    if (j === selfIndex) continue;
    const other = preparedTasks[j];
    if (other.taskId) {
      addIdAndParent(active, other.taskId);
      if (!other.taskId.includes('-') && other.explicitSummaryPath) {
        const parsedSum = normalizeSummaryFilename(other.explicitSummaryPath);
        if (parsedSum && parsedSum.baseId.toLowerCase().startsWith(`${other.taskId.toLowerCase()}-`)) {
          addIdAndParent(active, parsedSum.baseId);
        }
      }
    }
  }
  return active;
}

/**
 * Reconcile an instance's in-progress tasks against disk summary files, dependencies, and elapsed time.
 */
export function reconcileInstanceHealth({
  leadName = '',
  instDir = '',
  stateMtimeMs = null,
  inProgress = [],
  summaryFiles,
  knownDoneIds = [],
  pendingDecisionIds = [],
  nowMs = Date.now(),
  stallThresholdMs,
  orphanWindowMs = DEFAULT_ORPHAN_WINDOW_MS,
} = {}) {
  const resolvedThresholdMs = resolveStallThresholdMs(stallThresholdMs);
  const resolvedNowMs = typeof nowMs === 'number' && Number.isFinite(nowMs) ? nowMs : Date.now();
  const normalizedSummaries = normalizeSummaryList(summaryFiles, instDir);

  const byFileExact = new Map();
  const byFileLower = new Map();
  const byBaseIdLower = new Map();
  for (const entry of normalizedSummaries) {
    byFileExact.set(entry.file, entry);
    byFileLower.set(entry.file.toLowerCase(), entry);
    byBaseIdLower.set(entry.baseId.toLowerCase(), entry);
  }
  const summaryIndex = { byFileExact, byFileLower, byBaseIdLower };

  const pendingDecisionSet = new Set();
  if (pendingDecisionIds && typeof pendingDecisionIds[Symbol.iterator] === 'function') {
    for (const id of pendingDecisionIds) {
      addIdAndParent(pendingDecisionSet, id);
    }
  }

  const taskList = Array.isArray(inProgress) ? inProgress : [];
  const preparedTasks = taskList.map((rawTask) => {
    const taskObj =
      rawTask && typeof rawTask === 'object'
        ? rawTask
        : { title: String(rawTask || ''), raw: String(rawTask || '') };
    const rawText = extractTaskRawText(taskObj);
    const explicitSummaryPath = extractExplicitSummaryPath(taskObj, rawText);
    const taskId =
      typeof taskObj.taskId === 'string' && taskObj.taskId.trim()
        ? taskObj.taskId.trim()
        : typeof taskObj.id === 'string' && taskObj.id.trim()
          ? taskObj.id.trim()
          : null;
    const title =
      typeof taskObj.title === 'string' && taskObj.title.trim()
        ? taskObj.title.trim()
        : taskId || rawText;
    const agentId =
      typeof taskObj.agentId === 'string' && taskObj.agentId.trim()
        ? taskObj.agentId.trim()
        : (() => {
            const m = AGENT_TOKEN_RE.exec(rawText);
            return m ? m[1] : null;
          })();
    const dependsOn = normalizeDepList(taskObj, rawText);
    return { taskObj, rawText, explicitSummaryPath, taskId, title, agentId, dependsOn };
  });

  const tasks = [];
  const alerts = [];
  const matchedSummaryFilesLower = new Set();

  let readyToCollectCount = 0;
  let stalledCount = 0;
  let blockedCount = 0;
  let nextReadyCount = 0;
  let activeCount = 0;

  for (let i = 0; i < preparedTasks.length; i += 1) {
    const { taskObj, rawText, explicitSummaryPath, taskId, title, agentId, dependsOn } = preparedTasks[i];
    const matchedSummary = matchSummaryForTask(taskObj, rawText, explicitSummaryPath, summaryIndex);

    if (matchedSummary) {
      matchedSummaryFilesLower.add(matchedSummary.file.toLowerCase());
    } else if (explicitSummaryPath) {
      const parsedExp = normalizeSummaryFilename(explicitSummaryPath);
      if (parsedExp) matchedSummaryFilesLower.add(parsedExp.file.toLowerCase());
    }

    const explicitStartedMs =
      typeof taskObj.startedMs === 'number' && Number.isFinite(taskObj.startedMs)
        ? taskObj.startedMs
        : typeof taskObj.startedAtRaw === 'string' && taskObj.startedAtRaw.trim()
          ? parseSinceTimestamp(taskObj.startedAtRaw, resolvedNowMs)
          : parseStartedMs(rawText, resolvedNowMs);

    let effectiveStartMs = null;
    let startedSource = 'unknown';
    if (explicitStartedMs !== null) {
      effectiveStartMs = explicitStartedMs;
      startedSource = 'explicit';
    } else if (typeof stateMtimeMs === 'number' && Number.isFinite(stateMtimeMs)) {
      effectiveStartMs = stateMtimeMs;
      startedSource = 'state_mtime';
    }

    const elapsedMs = effectiveStartMs !== null ? Math.max(0, resolvedNowMs - effectiveStartMs) : null;

    const activeIds = buildActiveIdsExcluding(preparedTasks, i, pendingDecisionSet);
    const blockingDeps = dependsOn.filter((dep) => activeIds.has(dep.toLowerCase()));
    const hasQueuedMarker = QUEUED_MARKER_RE.test(rawText) || QUEUED_MARKER_RE.test(title);
    const isWaitingToStart = hasQueuedMarker || !agentId;

    let healthStatus = 'active';
    let readySummaryFile = null;
    let readySummaryMtimeMs = null;

    if (matchedSummary) {
      healthStatus = 'ready_to_collect';
      readySummaryFile = matchedSummary.relPath;
      readySummaryMtimeMs = matchedSummary.mtimeMs;
      readyToCollectCount += 1;
    } else if (dependsOn.length > 0 && blockingDeps.length > 0) {
      healthStatus = 'blocked';
      blockedCount += 1;
    } else if (dependsOn.length > 0 && blockingDeps.length === 0 && isWaitingToStart) {
      healthStatus = 'next_ready';
      nextReadyCount += 1;
    } else if (elapsedMs !== null && elapsedMs >= resolvedThresholdMs) {
      healthStatus = 'stalled';
      stalledCount += 1;
    } else {
      healthStatus = 'active';
      activeCount += 1;
    }

    const enriched = {
      ...taskObj,
      taskId,
      title,
      agentId,
      summaryPath: explicitSummaryPath || taskObj.summaryPath || null,
      dependsOn,
      blockingDeps,
      startedMs: effectiveStartMs,
      startedSource,
      elapsedMs,
      healthStatus,
      readySummaryFile,
      readySummaryMtimeMs,
    };
    tasks.push(enriched);

    if (healthStatus === 'ready_to_collect') {
      const label = taskId || title;
      alerts.push({
        kind: 'ready_to_collect',
        severity: 'warn',
        leadName,
        taskId,
        title,
        agentId: enriched.agentId || null,
        summaryFile: readySummaryFile,
        elapsedMs,
        message: `任务 ${label} 的简报 ${readySummaryFile} 已落盘但仍在「进行中」，请及时核收并清理 state.md`,
      });
    } else if (healthStatus === 'stalled') {
      const label = taskId || title;
      const elapsedMin = Math.round(elapsedMs / 60_000);
      alerts.push({
        kind: 'stalled',
        severity: 'warn',
        leadName,
        taskId,
        title,
        agentId: enriched.agentId || null,
        summaryFile: enriched.summaryPath,
        elapsedMs,
        startedSource,
        message: `任务 ${label} 已运行约 ${elapsedMin} 分钟且尚无就绪简报，疑似停滞，请检查子代理状态`,
      });
    }
  }

  // Identify recent unlinked summary files (informational only; never triggers needsAttention on its own)
  const doneLower = buildKnownDoneSet(knownDoneIds);
  const orphanSummaries = [];
  for (const entry of normalizedSummaries) {
    if (matchedSummaryFilesLower.has(entry.file.toLowerCase())) continue;
    if (doneLower.has(entry.baseId.toLowerCase()) || doneLower.has(entry.file.toLowerCase())) continue;
    if (entry.mtimeMs !== null && resolvedNowMs - entry.mtimeMs > orphanWindowMs) continue;
    orphanSummaries.push({
      file: entry.file,
      relPath: entry.relPath,
      baseId: entry.baseId,
      mtimeMs: entry.mtimeMs,
    });
  }

  return {
    leadName,
    nowMs: resolvedNowMs,
    stallThresholdMs: resolvedThresholdMs,
    tasks,
    readyToCollectCount,
    stalledCount,
    blockedCount,
    nextReadyCount,
    activeCount,
    orphanSummaries,
    orphanSummaryCount: orphanSummaries.length,
    needsAttention: Boolean(readyToCollectCount > 0 || stalledCount > 0),
    alerts,
  };
}
