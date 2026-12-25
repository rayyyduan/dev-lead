/**
 * Infrastructure Layer — Shared stateless validators, formatting primitives,
 * and atomic runtime file helpers (.panel-url, app-data discovery).
 *
 * Zero external dependencies — Node.js standard library ESM only.
 */

import { randomBytes } from 'node:crypto';
import {
  chmodSync,
  existsSync,
  mkdirSync,
  readFileSync,
  renameSync,
  unlinkSync,
  writeFileSync,
} from 'node:fs';
import { homedir } from 'node:os';
import { basename, dirname, isAbsolute, join, resolve as resolvePath } from 'node:path';

const SAFE_NAME_RE = /^[^\s/\\.][^\s/\\]{0,47}$/;
const SAFE_HARNESS_ID_RE = /^[a-z0-9][a-z0-9._-]{0,47}$/;
const CONV_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._/-]{3,127}$/;
const MODEL_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$/;

export function getDevLeadHome(overrideHome) {
  const raw = (overrideHome || process.env.DEV_LEAD_HOME || '').trim();
  if (!raw) return join(homedir(), '.local', 'share', 'dev-lead');
  if (raw === '~') return homedir();
  if (raw.startsWith('~/') || raw.startsWith('~\\')) return join(homedir(), raw.slice(2));
  return resolvePath(raw);
}

export function isValidHarnessId(raw) {
  if (typeof raw !== 'string') return false;
  const key = raw.trim().toLowerCase();
  return Boolean(key) && !key.includes('..') && SAFE_HARNESS_ID_RE.test(key);
}

export function normalizeHarness(raw, fallback = 'antigravity', { aliases = null } = {}) {
  if (typeof raw === 'string') {
    const key = raw.trim().toLowerCase();
    if (key && !key.includes('..') && SAFE_HARNESS_ID_RE.test(key)) {
      if (aliases && typeof aliases === 'object') {
        const mapped = aliases instanceof Map ? aliases.get(key) : aliases[key];
        if (typeof mapped === 'string' && mapped.trim()) return mapped.trim().toLowerCase();
      }
      return key;
    }
  }
  return fallback;
}

export function isValidInstanceName(name) {
  return typeof name === 'string' && Boolean(name) && !name.includes('..') && SAFE_NAME_RE.test(name);
}

export function isValidConvId(id) {
  return typeof id === 'string' && Boolean(id) && !id.includes('..') && CONV_ID_RE.test(id);
}

export function isValidModel(model) {
  return typeof model === 'string' && Boolean(model) && MODEL_ID_RE.test(model);
}

export function formatDecisionMessage({ decisionId = '', title = '', selectedOption = '', note = '' } = {}) {
  const opt = String(selectedOption || '').trim();
  const extra = String(note || '').trim();
  if (!opt && !extra) return '';
  const content = opt && extra ? `${opt}；补充：${extra}` : opt || extra;
  const idStr = String(decisionId || '').trim();
  const titleStr = String(title || '').trim();
  let tag = '[拍板]';
  if (idStr && titleStr) tag = `[拍板 ${idStr} · ${titleStr}]`;
  else if (idStr) tag = `[拍板 ${idStr}]`;
  else if (titleStr) tag = `[拍板 ${titleStr}]`;
  return `${tag} ${content}`;
}

export function computeSnoozeUntilMs(duration, untilMs, nowMs = Date.now()) {
  if (typeof untilMs === 'number' && Number.isFinite(untilMs) && untilMs > nowMs) {
    return Math.round(untilMs);
  }
  const dur = String(duration || '').trim().toLowerCase();
  if (dur === '15m') return nowMs + 15 * 60_000;
  if (dur === '1h') return nowMs + 60 * 60_000;
  if (dur === 'tomorrow') {
    const d = new Date(nowMs);
    d.setDate(d.getDate() + 1);
    d.setHours(9, 0, 0, 0);
    return d.getTime();
  }
  return null;
}

export function atomicWriteText(targetPath, content, mode = 0o600) {
  const dir = dirname(targetPath);
  mkdirSync(dir, { recursive: true });
  const suffix = randomBytes(4).toString('hex');
  const tmp = join(dir, `.${basename(targetPath)}.${process.pid}.${suffix}.tmp`);
  writeFileSync(tmp, content, { encoding: 'utf-8', mode });
  renameSync(tmp, targetPath);
  try {
    chmodSync(targetPath, mode);
  } catch {
    // Best-effort permission hardening on non-POSIX filesystems.
  }
}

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
