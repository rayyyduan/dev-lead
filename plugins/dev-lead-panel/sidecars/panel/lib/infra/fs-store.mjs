/**
 * Infrastructure Layer — Atomic file persistence for .snooze.json,
 * .pending-ack.json, .panel-url, .owner / .owner.json, inbox.jsonl,
 * and Antigravity scratch bindings.
 */

import { randomBytes } from 'node:crypto';
import {
  appendFileSync,
  chmodSync,
  existsSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  renameSync,
  statSync,
  unlinkSync,
  writeFileSync,
} from 'node:fs';
import { homedir } from 'node:os';
import { basename, dirname, isAbsolute, join, resolve as resolvePath, sep } from 'node:path';
import { isValidConvId, isValidInstanceName } from '../domain/parser.mjs';

export const PENDING_ACK_TTL_MS = 10 * 60 * 1000;
export const INBOX_FILENAME = 'inbox.jsonl';
export const VALID_HARNESSES = new Set(['antigravity', 'claude', 'codex', 'cursor']);

export function normalizeHarness(raw, fallback = 'antigravity') {
  if (typeof raw === 'string') {
    const normalized = raw.trim().toLowerCase();
    if (VALID_HARNESSES.has(normalized)) return normalized;
  }
  return fallback;
}

export function atomicWriteText(targetPath, content, mode = 0o600) {
  const dir = dirname(targetPath);
  mkdirSync(dir, { recursive: true });
  const suffix = randomBytes(4).toString('hex');
  const tmp = join(dir, `.${basename(targetPath)}.${process.pid}.${suffix}.tmp`);
  writeFileSync(tmp, content, { encoding: 'utf-8', mode });
  renameSync(tmp, targetPath);
}

export function getAppDataDirs() {
  const dirs = [];
  const raw = (process.env.ANTIGRAVITY_SIDECAR_APP_DATA_DIR || '').trim();
  if (raw && isAbsolute(raw) && !/[\0,;]/.test(raw)) {
    dirs.push(resolvePath(raw));
  }
  const execData = (process.env.ANTIGRAVITY_EXECUTABLE_DATA_DIR || '').trim();
  if (execData && isAbsolute(execData)) {
    for (let d = resolvePath(execData); d !== dirname(d); d = dirname(d)) {
      if (basename(d) === 'sidecar_data') {
        dirs.push(dirname(d));
        break;
      }
    }
  }
  const defaultDir = join(homedir(), '.gemini', 'antigravity');
  if (!dirs.includes(defaultDir) && existsSync(defaultDir)) {
    dirs.push(defaultDir);
  }
  return dirs;
}

export function readScratchBoundInstance(conversationId) {
  if (!isValidConvId(conversationId)) return '';
  for (const appDir of getAppDataDirs()) {
    const brainRoot = resolvePath(appDir, 'brain');
    const candidate = resolvePath(brainRoot, ...conversationId.split('/'), 'scratch', '.dev-lead');
    if (!candidate.startsWith(brainRoot.endsWith(sep) ? brainRoot : brainRoot + sep)) continue;
    try {
      if (existsSync(candidate)) {
        const name = readFileSync(candidate, 'utf-8').trim();
        if (isValidInstanceName(name)) return name;
      }
    } catch {
      // Ignore unreadable scratch files.
    }
  }
  return '';
}

export function readInstanceOwner(devLeadHome, leadName) {
  if (!isValidInstanceName(leadName)) return '';
  const ownerFile = join(devLeadHome, leadName, '.owner');
  if (!existsSync(ownerFile)) return '';
  try {
    return readFileSync(ownerFile, 'utf-8').trim();
  } catch {
    return '';
  }
}

function resolveInstanceDir(devLeadHome, leadName) {
  if (typeof devLeadHome !== 'string' || !devLeadHome.trim()) return null;
  if (!isValidInstanceName(leadName)) return null;
  const baseDir = resolvePath(devLeadHome);
  const instDir = resolvePath(baseDir, leadName);
  const expectedPrefix = baseDir.endsWith(sep) ? baseDir : `${baseDir}${sep}`;
  if (!instDir.startsWith(expectedPrefix)) return null;
  return instDir;
}

/**
 * Read structured instance owner metadata from `<devLeadHome>/<leadName>/.owner.json`
 * (`{ conversationId, harness, cwd, updatedAt }`), falling back to legacy `.owner`
 * with `harness = 'antigravity'` when absent or malformed.
 */
export function readInstanceOwnerMeta(devLeadHome, leadName) {
  const empty = { conversationId: '', harness: 'antigravity', cwd: '', updatedAt: '' };
  const instDir = resolveInstanceDir(devLeadHome, leadName);
  if (!instDir) return empty;

  const ownerJsonPath = join(instDir, '.owner.json');
  if (existsSync(ownerJsonPath)) {
    try {
      const raw = readFileSync(ownerJsonPath, 'utf-8').trim();
      if (raw) {
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
          const conversationId =
            typeof parsed.conversationId === 'string' && parsed.conversationId.trim()
              ? parsed.conversationId.trim()
              : readInstanceOwner(devLeadHome, leadName);
          return {
            conversationId,
            harness: normalizeHarness(parsed.harness, 'antigravity'),
            cwd: typeof parsed.cwd === 'string' ? parsed.cwd.trim() : '',
            updatedAt: typeof parsed.updatedAt === 'string' ? parsed.updatedAt.trim() : '',
          };
        }
      }
    } catch {
      // Malformed .owner.json — fall back to legacy .owner below.
    }
  }

  return {
    conversationId: readInstanceOwner(devLeadHome, leadName),
    harness: 'antigravity',
    cwd: '',
    updatedAt: '',
  };
}

/**
 * Safely resolve `<devLeadHome>/<leadName>/inbox.jsonl` while preventing path traversal.
 */
export function resolveInboxPath(devLeadHome, leadName) {
  const instDir = resolveInstanceDir(devLeadHome, leadName);
  if (!instDir) return null;
  return join(instDir, INBOX_FILENAME);
}

/**
 * Atomically append a single-line JSON decision entry (mode 0600) to
 * `<devLeadHome>/<leadName>/inbox.jsonl`, strictly aligned with `hooks/dev-lead-hook.py`
 * `consume_inbox` (`id`, `ts`, `iso`, `createdAt`, `leadName`, `decisionId`, `title`,
 * `selectedOption`, `note`, `message`, `source: 'panel'`).
 */
export function appendInboxMessage(devLeadHome, leadName, entry) {
  const inboxPath = resolveInboxPath(devLeadHome, leadName);
  if (!inboxPath) {
    throw Object.assign(new Error(`Invalid leadName for inbox message: ${String(leadName || '')}`), {
      statusCode: 400,
    });
  }
  if (!entry || typeof entry !== 'object' || Array.isArray(entry)) {
    throw Object.assign(new Error('Inbox entry must be an object'), { statusCode: 400 });
  }

  const message = String(entry.message || '').trim();
  if (!message) {
    throw Object.assign(new Error('Inbox message must not be empty'), { statusCode: 400 });
  }

  const ts =
    typeof entry.ts === 'number' && Number.isFinite(entry.ts)
      ? Math.round(entry.ts)
      : Date.now();
  const iso =
    typeof entry.iso === 'string' && entry.iso.trim()
      ? entry.iso.trim()
      : new Date(ts).toISOString();
  const id =
    typeof entry.id === 'string' && entry.id.trim()
      ? entry.id.trim()
      : `panel-${ts}-${randomBytes(4).toString('hex')}`;

  const record = {
    id,
    ts,
    iso,
    createdAt: iso,
    leadName,
    decisionId: String(entry.decisionId || '').trim(),
    title: String(entry.title || '').trim(),
    selectedOption: String(entry.selectedOption || '').trim(),
    note: String(entry.note || '').trim(),
    message,
    source: typeof entry.source === 'string' && entry.source.trim() ? entry.source.trim() : 'panel',
  };
  if (typeof entry.conversationId === 'string' && entry.conversationId.trim()) {
    record.conversationId = entry.conversationId.trim();
  }
  if (typeof entry.harness === 'string' && entry.harness.trim()) {
    record.harness = normalizeHarness(entry.harness, 'antigravity');
  }

  const line = `${JSON.stringify(record)}\n`;
  mkdirSync(dirname(inboxPath), { recursive: true });
  appendFileSync(inboxPath, line, { encoding: 'utf-8', mode: 0o600 });
  try {
    chmodSync(inboxPath, 0o600);
  } catch {
    // Best-effort permission hardening on non-POSIX filesystems.
  }

  return record;
}

export function readInstanceSummaryList(devLeadHome, instanceName, limit = 8) {
  if (!isValidInstanceName(instanceName)) return [];
  const reportsDir = join(devLeadHome, instanceName, 'reports');
  if (!existsSync(reportsDir)) return [];
  try {
    return readdirSync(reportsDir)
      .filter((f) => f.endsWith('.summary.md') && !f.startsWith('.'))
      .map((file) => {
        const full = join(reportsDir, file);
        const st = statSync(full);
        return { file, mtimeMs: st.mtimeMs, full };
      })
      .sort((a, b) => b.mtimeMs - a.mtimeMs)
      .slice(0, limit)
      .map(({ file, mtimeMs, full }) => {
        const baseId = file.slice(0, -'.summary.md'.length);
        const reportName = baseId ? `${baseId}.md` : '';
        let reportFile = null;
        if (reportName && !reportName.startsWith('.')) {
          try {
            const reportFull = join(reportsDir, reportName);
            if (existsSync(reportFull) && statSync(reportFull).isFile()) {
              reportFile = `reports/${reportName}`;
            }
          } catch {
            reportFile = null;
          }
        }
        return {
          file,
          mtimeMs,
          preview: readFileSync(full, 'utf-8').trim().split(/\r?\n/).slice(0, 8).join('\n'),
          reportFile,
        };
      });
  } catch {
    return [];
  }
}

// ---------- Snooze Store (.snooze.json) ----------

export function loadSnoozeMap(devLeadHome, nowMs = Date.now()) {
  const snoozeFile = join(devLeadHome, '.snooze.json');
  if (!existsSync(snoozeFile)) return {};
  try {
    const raw = readFileSync(snoozeFile, 'utf-8').trim();
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {};
    const active = {};
    for (const [k, entry] of Object.entries(parsed)) {
      if (entry && typeof entry === 'object' && typeof entry.untilMs === 'number' && entry.untilMs > nowMs) {
        active[k] = entry;
      }
    }
    return active;
  } catch {
    return {};
  }
}

export function saveSnoozeMap(devLeadHome, map) {
  const snoozeFile = join(devLeadHome, '.snooze.json');
  atomicWriteText(snoozeFile, `${JSON.stringify(map, null, 2)}\n`, 0o600);
}

// ---------- Persistent In-Flight / Pending-Ack Store (.pending-ack.json) ----------

export function loadPendingAckMap(devLeadHome, nowMs = Date.now()) {
  const ackFile = join(devLeadHome, '.pending-ack.json');
  if (!existsSync(ackFile)) return {};
  try {
    const raw = readFileSync(ackFile, 'utf-8').trim();
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {};
    const active = {};
    for (const [k, entry] of Object.entries(parsed)) {
      if (
        entry &&
        typeof entry === 'object' &&
        typeof entry.expiresAtMs === 'number' &&
        entry.expiresAtMs > nowMs
      ) {
        active[k] = entry;
      }
    }
    return active;
  } catch {
    return {};
  }
}

export function savePendingAckMap(devLeadHome, map) {
  const ackFile = join(devLeadHome, '.pending-ack.json');
  atomicWriteText(ackFile, `${JSON.stringify(map, null, 2)}\n`, 0o600);
}

export function recordPendingAck(devLeadHome, entry, nowMs = Date.now()) {
  if (!entry?.key) return;
  const map = loadPendingAckMap(devLeadHome, nowMs);
  map[entry.key] = {
    key: entry.key,
    leadName: entry.leadName || '',
    decisionId: entry.decisionId || '',
    title: entry.title || '',
    owner: entry.owner || '',
    ...(entry.harness ? { harness: normalizeHarness(entry.harness, 'antigravity') } : {}),
    ...(entry.delivery ? { delivery: String(entry.delivery) } : {}),
    selectedOption: entry.selectedOption || '',
    note: entry.note || '',
    message: entry.message || '',
    sentAtMs: nowMs,
    expiresAtMs: nowMs + PENDING_ACK_TTL_MS,
  };
  savePendingAckMap(devLeadHome, map);
}

/**
 * Reconcile persisted pending-ack entries against live decision keys in state.md.
 * Entries that expired or were removed from state.md by the agent are pruned on disk.
 */
export function reconcilePendingAckMap(devLeadHome, liveKeys, nowMs = Date.now()) {
  const ackFile = join(devLeadHome, '.pending-ack.json');
  if (!existsSync(ackFile)) return {};

  let rawObj = null;
  try {
    const raw = readFileSync(ackFile, 'utf-8').trim();
    if (!raw) return {};
    rawObj = JSON.parse(raw);
    if (!rawObj || typeof rawObj !== 'object' || Array.isArray(rawObj)) return {};
  } catch {
    return {};
  }

  const active = {};
  let changed = false;

  for (const [k, entry] of Object.entries(rawObj)) {
    const validEntry =
      entry &&
      typeof entry === 'object' &&
      typeof entry.expiresAtMs === 'number' &&
      entry.expiresAtMs > nowMs &&
      liveKeys.has(k);
    if (validEntry) {
      active[k] = entry;
    } else {
      changed = true;
    }
  }

  if (changed) {
    try {
      savePendingAckMap(devLeadHome, active);
    } catch {
      // Best-effort reconciliation write.
    }
  }
  return active;
}

export function clearPendingAck(devLeadHome, { key = '', all = false, leadName = '' } = {}, nowMs = Date.now()) {
  const map = loadPendingAckMap(devLeadHome, nowMs);
  let clearedCount = 0;
  if (all) {
    for (const k of Object.keys(map)) {
      if (!leadName || map[k].leadName === leadName || k.startsWith(`${leadName}::`)) {
        delete map[k];
        clearedCount += 1;
      }
    }
  } else if (key && Object.hasOwn(map, key)) {
    delete map[key];
    clearedCount = 1;
  }
  if (clearedCount > 0) {
    savePendingAckMap(devLeadHome, map);
  }
  return clearedCount;
}

// ---------- Panel URL File (.panel-url) ----------

export function writePanelUrlAtomic(devLeadHome, panelUrl) {
  const target = join(devLeadHome, '.panel-url');
  atomicWriteText(target, `${panelUrl}\n`, 0o600);
  return target;
}

export function cleanupPanelUrl(panelUrlFile, expectedUrl) {
  if (!panelUrlFile || !expectedUrl) return;
  try {
    if (existsSync(panelUrlFile) && readFileSync(panelUrlFile, 'utf-8').trim() === expectedUrl) {
      unlinkSync(panelUrlFile);
    }
  } catch {
    // Best-effort cleanup on shutdown.
  }
}
