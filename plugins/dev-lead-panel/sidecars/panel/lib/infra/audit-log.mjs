/**
 * Infrastructure Layer — Append-only immutable per-instance audit log
 * (`~/.local/share/dev-lead/<lead>/events.jsonl`, mode 0600).
 * Zero external dependencies — Node.js standard library ESM only.
 */

import {
  appendFileSync,
  chmodSync,
  closeSync,
  existsSync,
  mkdirSync,
  openSync,
  readFileSync,
  readSync,
  statSync,
} from 'node:fs';
import { dirname, join, resolve as resolvePath, sep } from 'node:path';
import { isValidInstanceName } from '../domain/parser.mjs';

export const AUDIT_LOG_FILENAME = 'events.jsonl';
export const DEFAULT_AUDIT_LIMIT = 20;
export const MAX_AUDIT_LIMIT = 500;

const MAX_TAIL_READ_BYTES = 2 * 1024 * 1024;

/**
 * Safely resolve `<devLeadHome>/<leadName>/events.jsonl` while preventing path traversal.
 */
export function resolveAuditLogPath(devLeadHome, leadName) {
  if (typeof devLeadHome !== 'string' || !devLeadHome.trim()) return null;
  if (!isValidInstanceName(leadName)) return null;

  const baseDir = resolvePath(devLeadHome);
  const instDir = resolvePath(baseDir, leadName);
  const expectedPrefix = baseDir.endsWith(sep) ? baseDir : `${baseDir}${sep}`;
  if (!instDir.startsWith(expectedPrefix)) return null;

  return join(instDir, AUDIT_LOG_FILENAME);
}

/**
 * Append a single immutable JSONL event to `<devLeadHome>/<leadName>/events.jsonl` (mode 0600).
 * Automatically attaches `ts` (epoch ms) and `iso` (ISO-8601 UTC string).
 * Fail-open: silently ignores any validation or I/O failure and returns boolean success.
 */
export function appendAuditEvent(devLeadHome, leadName, event) {
  try {
    const logPath = resolveAuditLogPath(devLeadHome, leadName);
    if (!logPath) return false;
    if (!event || typeof event !== 'object' || Array.isArray(event)) return false;

    const ts =
      typeof event.ts === 'number' && Number.isFinite(event.ts)
        ? Math.round(event.ts)
        : Date.now();
    const iso =
      typeof event.iso === 'string' && event.iso.trim()
        ? event.iso.trim()
        : new Date(ts).toISOString();

    const record = {
      ts,
      iso,
      ...event,
      ts,
      iso,
    };

    const line = `${JSON.stringify(record)}\n`;
    mkdirSync(dirname(logPath), { recursive: true });
    appendFileSync(logPath, line, { encoding: 'utf-8', mode: 0o600 });
    try {
      chmodSync(logPath, 0o600);
    } catch {
      // Best-effort permission hardening (non-fatal on platforms without POSIX chmod).
    }
    return true;
  } catch {
    return false;
  }
}

function readTailText(filePath) {
  const st = statSync(filePath);
  if (!st.isFile() || st.size === 0) return '';
  if (st.size <= MAX_TAIL_READ_BYTES) {
    return readFileSync(filePath, 'utf-8');
  }

  const offset = st.size - MAX_TAIL_READ_BYTES;
  const buf = Buffer.allocUnsafe(MAX_TAIL_READ_BYTES);
  const fd = openSync(filePath, 'r');
  let bytesRead = 0;
  try {
    bytesRead = readSync(fd, buf, 0, MAX_TAIL_READ_BYTES, offset);
  } finally {
    closeSync(fd);
  }
  const chunk = buf.subarray(0, bytesRead);
  const firstNewline = chunk.indexOf(0x0a);
  if (firstNewline === -1) return '';
  return chunk.subarray(firstNewline + 1).toString('utf-8');
}

function extractEventTimestampMs(record) {
  if (typeof record.ts === 'number' && Number.isFinite(record.ts)) {
    return record.ts;
  }
  if (typeof record.iso === 'string' && record.iso.trim()) {
    const parsed = Date.parse(record.iso);
    if (Number.isFinite(parsed)) return parsed;
  }
  return 0;
}

/**
 * Safely read the most recent valid JSONL audit events in reverse chronological order.
 * Malformed or non-object lines are skipped without failing.
 */
export function readRecentAuditEvents(devLeadHome, leadName, { limit = DEFAULT_AUDIT_LIMIT } = {}) {
  try {
    const logPath = resolveAuditLogPath(devLeadHome, leadName);
    if (!logPath || !existsSync(logPath)) return [];

    const numericLimit = typeof limit === 'number' && Number.isFinite(limit) ? Math.floor(limit) : DEFAULT_AUDIT_LIMIT;
    if (numericLimit <= 0) return [];
    const safeLimit = Math.min(numericLimit, MAX_AUDIT_LIMIT);

    const rawText = readTailText(logPath);
    if (!rawText) return [];

    const entries = [];
    const lines = rawText.split(/\r?\n/);
    for (let i = 0; i < lines.length; i += 1) {
      const trimmed = lines[i].trim();
      if (!trimmed) continue;
      let parsed;
      try {
        parsed = JSON.parse(trimmed);
      } catch {
        continue;
      }
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) continue;
      entries.push({
        seq: i,
        ts: extractEventTimestampMs(parsed),
        record: parsed,
      });
    }

    entries.sort((a, b) => {
      if (b.ts !== a.ts) return b.ts - a.ts;
      return b.seq - a.seq;
    });

    return entries.slice(0, safeLimit).map((item) => item.record);
  } catch {
    return [];
  }
}
