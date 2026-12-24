#!/usr/bin/env node
/**
 * Zero-dependency Antigravity Sidecar Web UI server for dev-lead.
 *
 * Host environment variables:
 *   ANTIGRAVITY_SIDECAR_WEB_PORT  - Loopback port to bind on 127.0.0.1 (0 = ephemeral)
 *   ANTIGRAVITY_SIDECAR_UI_TOKEN  - Shared token required on /api/* and /_sidecar/*
 *   ANTIGRAVITY_AGENTAPI_EXE      - Language server binary (invoked as `<exe> agentapi ...`)
 *   ANTIGRAVITY_LS_ADDRESS        - Language server address
 *   ANTIGRAVITY_CSRF_TOKEN        - Language server CSRF token
 *   DEV_LEAD_HOME                 - Override state directory (default ~/.local/share/dev-lead)
 */

import { execFile } from 'node:child_process';
import { randomBytes, timingSafeEqual } from 'node:crypto';
import {
  createReadStream,
  existsSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  realpathSync,
  renameSync,
  statSync,
  unlinkSync,
  watch,
  writeFileSync,
} from 'node:fs';
import { createServer } from 'node:http';
import { homedir } from 'node:os';
import { basename, dirname, extname, isAbsolute, join, resolve as resolvePath, sep } from 'node:path';
import { fileURLToPath } from 'node:url';
import { getDevLeadHome, parseStateMarkdown, scanDevLeadHome } from './parser.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
const BIND_HOST = '127.0.0.1';
const SERVICE_NAME = 'dev-lead-panel';
const SERVICE_VERSION = '0.2.0';
const MAX_JSON_BODY_BYTES = 64 * 1024;
const AGENTAPI_TIMEOUT_MS = 15_000;
const DECIDE_DEDUP_WINDOW_MS = 5_000;
const SSE_DEBOUNCE_MS = 200;
const SSE_KEEPALIVE_MS = 15_000;
const START_TIME = Date.now();

const CONV_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._/-]{3,127}$/;
const INSTANCE_NAME_RE = /^[^\s/\\.][^\s/\\]{0,47}$/;
const MODEL_RE = /^[A-Za-z0-9._:-]{1,64}$/;

const MIME_TYPES = {
  '.mp4': 'video/mp4',
  '.mov': 'video/quicktime',
  '.webm': 'video/webm',
  '.m4v': 'video/mp4',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.webp': 'image/webp',
  '.gif': 'image/gif',
  '.svg': 'image/svg+xml',
  '.md': 'text/markdown; charset=utf-8',
  '.markdown': 'text/markdown; charset=utf-8',
  '.txt': 'text/plain; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.html': 'text/html; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.js': 'application/javascript; charset=utf-8',
};

const STANDALONE_PRELOAD_SHIM = `(function () {
  const injected = typeof window.__ANTIGRAVITY_SIDECAR_CONFIG__ === 'object' && window.__ANTIGRAVITY_SIDECAR_CONFIG__
    ? window.__ANTIGRAVITY_SIDECAR_CONFIG__ : null;
  const rawSearch = typeof window.__ANTIGRAVITY_SIDECAR_SEARCH__ === 'string' && window.__ANTIGRAVITY_SIDECAR_SEARCH__
    ? window.__ANTIGRAVITY_SIDECAR_SEARCH__ : (window.location.search || '');
  const params = new URLSearchParams(rawSearch.startsWith('?') ? rawSearch : (rawSearch ? '?' + rawSearch : ''));
  const token = (injected && typeof injected.token === 'string' ? injected.token : null) ?? params.get('token') ?? '';
  const conversationId = (injected && typeof injected.conversationId === 'string' ? injected.conversationId : null)
    ?? params.get('conversationId') ?? '';

  function secureFetch(url, options = {}) {
    const headers = new Headers(options.headers || {});
    if (!headers.has('Content-Type') && options.body) {
      headers.set('Content-Type', 'application/json');
    }
    if (token) headers.set('X-Sidecar-Token', token);
    return fetch(url, { ...options, headers });
  }

  window.sidecar = {
    conversationId,
    token,
    fetch: secureFetch,
    getWorkspaceUris: () => Promise.resolve([]),
    onWorkspaceChange: () => () => {},
    agent: {
      async sendMessage(message, convId) {
        const res = await secureFetch('/_sidecar/send-message', {
          method: 'POST',
          body: JSON.stringify({ conversationId: convId || conversationId, message }),
        });
        if (!res.ok) throw new Error(await res.text());
        return res.json();
      },
      async getConversationMetadata(convId) {
        const res = await secureFetch('/_sidecar/get-conversation-metadata', {
          method: 'POST',
          body: JSON.stringify({ conversationId: convId || conversationId }),
        });
        if (!res.ok) throw new Error(await res.text());
        return res.json();
      },
    },
    ui: {
      toggleAuxPane(request) {
        if (window.parent && window.parent !== window) {
          window.parent.postMessage({ type: 'toggle-aux-pane', payload: request }, '*');
        }
      },
      toggleConversation(convId, options) {
        if (window.parent && window.parent !== window) {
          const payload = options && typeof options === 'object' ? { conversationId: convId, ...options } : { conversationId: convId };
          window.parent.postMessage({ type: 'toggle-conversation', payload }, '*');
        }
      },
      setTabTitle(title) {
        if (window.parent && window.parent !== window) {
          window.parent.postMessage({ type: 'set-tab-title', payload: { title: typeof title === 'string' ? title : null } }, '*');
        }
      },
      openExternal(url) {
        if (window.parent && window.parent !== window) {
          window.parent.postMessage({ type: 'open-external', payload: { url } }, '*');
          return;
        }
        window.open(url, '_blank', 'noopener,noreferrer');
      },
    },
  };
})();
`;

function getAppDataDirs() {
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

function loadPreloadJs() {
  try {
    const resolved = import.meta.resolve('sidecar_sdk');
    const sdkPath = fileURLToPath(resolved);
    const candidate = join(dirname(sdkPath), 'preload.js');
    if (existsSync(candidate)) {
      return readFileSync(candidate, 'utf-8');
    }
  } catch {
    // Fallback to known disk locations when launched outside register_loader.js.
  }
  for (const appDir of getAppDataDirs()) {
    const candidate = join(appDir, 'lib', 'node_modules', 'sidecar_sdk', 'preload.js');
    if (existsSync(candidate)) {
      return readFileSync(candidate, 'utf-8');
    }
  }
  return STANDALONE_PRELOAD_SHIM;
}

function isValidConvId(id) {
  return typeof id === 'string' && !id.includes('..') && CONV_ID_RE.test(id);
}

function isValidInstanceName(name) {
  return typeof name === 'string' && !name.includes('..') && INSTANCE_NAME_RE.test(name);
}

function safeTokenEqual(expected, provided) {
  if (typeof expected !== 'string' || typeof provided !== 'string') return false;
  const a = Buffer.from(expected, 'utf-8');
  const b = Buffer.from(provided, 'utf-8');
  if (a.length !== b.length) return false;
  return timingSafeEqual(a, b);
}

function validateToken(req, url, expectedToken) {
  if (!expectedToken) return true;
  const headerVal = req.headers['x-sidecar-token'];
  const provided = (typeof headerVal === 'string' && headerVal) || url.searchParams.get('token') || '';
  return safeTokenEqual(expectedToken, provided);
}

function readJsonBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    req.on('data', (chunk) => {
      total += chunk.length;
      if (total > MAX_JSON_BODY_BYTES) {
        reject(Object.assign(new Error('Request body too large'), { statusCode: 413 }));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => {
      const raw = Buffer.concat(chunks).toString('utf-8').trim();
      if (!raw) {
        resolve({});
        return;
      }
      try {
        const parsed = JSON.parse(raw);
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
          reject(Object.assign(new Error('JSON body must be an object'), { statusCode: 400 }));
          return;
        }
        resolve(parsed);
      } catch {
        reject(Object.assign(new Error('Invalid JSON body'), { statusCode: 400 }));
      }
    });
    req.on('error', (err) => reject(err));
  });
}

function sendJson(res, status, obj) {
  const payload = JSON.stringify(obj);
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store',
  });
  res.end(payload);
}

function atomicWriteText(targetPath, content, mode = 0o600) {
  const dir = dirname(targetPath);
  mkdirSync(dir, { recursive: true });
  const suffix = randomBytes(4).toString('hex');
  const tmp = join(dir, `.${basename(targetPath)}.${process.pid}.${suffix}.tmp`);
  writeFileSync(tmp, content, { encoding: 'utf-8', mode });
  renameSync(tmp, targetPath);
}

function readScratchBoundInstance(conversationId) {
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

function readInstanceSummaryList(devLeadHome, instanceName, limit = 8) {
  const reportsDir = join(devLeadHome, instanceName, 'reports');
  if (!existsSync(reportsDir)) return [];
  try {
    return readdirSync(reportsDir)
      .filter((f) => f.endsWith('.summary.md'))
      .map((file) => {
        const full = join(reportsDir, file);
        const st = statSync(full);
        return { file, mtimeMs: st.mtimeMs, full };
      })
      .sort((a, b) => b.mtimeMs - a.mtimeMs)
      .slice(0, limit)
      .map(({ file, full }) => ({
        file,
        preview: readFileSync(full, 'utf-8').trim().split(/\r?\n/).slice(0, 8).join('\n'),
      }));
  } catch {
    return [];
  }
}

function loadSnoozeMap(devLeadHome, nowMs = Date.now()) {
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

function saveSnoozeMap(devLeadHome, map) {
  const snoozeFile = join(devLeadHome, '.snooze.json');
  atomicWriteText(snoozeFile, `${JSON.stringify(map, null, 2)}\n`, 0o600);
}

export function computeSnoozeUntilMs(duration, untilMsInput, nowMs = Date.now()) {
  if (typeof untilMsInput === 'number' && Number.isFinite(untilMsInput) && untilMsInput > nowMs) {
    return Math.round(untilMsInput);
  }
  const dur = String(duration || '').trim().toLowerCase();
  if (dur === '15m') return nowMs + 15 * 60 * 1000;
  if (dur === '1h') return nowMs + 60 * 60 * 1000;
  if (dur === 'tomorrow') {
    const d = new Date(nowMs);
    d.setDate(d.getDate() + 1);
    d.setHours(9, 0, 0, 0);
    return d.getTime();
  }
  return null;
}

function resolveCurrentLead(instances, conversationId) {
  if (!conversationId) return { name: null, source: null };
  const byOwner = instances.find((inst) => inst.owner === conversationId);
  if (byOwner) return { name: byOwner.name, source: 'owner' };
  const scratchName = readScratchBoundInstance(conversationId);
  if (scratchName && instances.some((inst) => inst.name === scratchName)) {
    return { name: scratchName, source: 'scratch' };
  }
  return { name: null, source: null };
}

function buildDecisionsResponse(devLeadHome, { conversationId, scopeParam, leadParam, includeSnoozed, panelUrl }) {
  const nowMs = Date.now();
  const scanned = scanDevLeadHome(devLeadHome, { nowMs });
  const { name: currentLead, source: matchSource } = resolveCurrentLead(scanned, conversationId);
  const snoozeMap = loadSnoozeMap(devLeadHome, nowMs);

  let scope = 'all';
  if (scopeParam === 'current' || scopeParam === 'all') {
    scope = scopeParam;
  } else if (leadParam && isValidInstanceName(leadParam)) {
    scope = 'lead';
  } else if (currentLead) {
    scope = 'current';
  }

  const allDecisions = [];
  const instancesMeta = [];

  for (const inst of scanned) {
    let activeCount = 0;
    let instSnoozed = 0;
    let oldestSinceMs = null;

    for (const dec of inst.parsed.decisions) {
      const snoozeEntry = snoozeMap[dec.key] || null;
      const isSnoozed = Boolean(snoozeEntry && snoozeEntry.untilMs > nowMs);
      const enriched = {
        ...dec,
        snoozedUntilMs: isSnoozed ? snoozeEntry.untilMs : null,
      };
      allDecisions.push(enriched);

      if (isSnoozed) {
        instSnoozed += 1;
      } else {
        activeCount += 1;
        if (oldestSinceMs === null || dec.sinceMs < oldestSinceMs) {
          oldestSinceMs = dec.sinceMs;
        }
      }
    }

    instancesMeta.push({
      name: inst.name,
      owner: inst.owner,
      header: inst.header,
      updatedAt: inst.updatedAt,
      isCurrent: Boolean(currentLead && inst.name === currentLead),
      pendingCount: activeCount,
      snoozedCount: instSnoozed,
      oldestSinceMs,
    });
  }

  // Filter by scope
  let scopedDecisions = allDecisions;
  let activeLeadFilter = null;
  if (leadParam && isValidInstanceName(leadParam)) {
    activeLeadFilter = leadParam;
    scopedDecisions = allDecisions.filter((d) => d.leadName === leadParam);
  } else if (scope === 'current') {
    activeLeadFilter = currentLead;
    scopedDecisions = currentLead ? allDecisions.filter((d) => d.leadName === currentLead) : [];
  }

  // Sort oldest (longest waiting) first; deterministic tie-break
  const sortDecisions = (list) =>
    list.sort((a, b) => {
      if (a.sinceMs !== b.sinceMs) return a.sinceMs - b.sinceMs;
      if (a.leadName !== b.leadName) return a.leadName.localeCompare(b.leadName);
      return a.decisionId.localeCompare(b.decisionId);
    });

  const activeInScope = [];
  const snoozedInScope = [];
  for (const dec of scopedDecisions) {
    if (dec.snoozedUntilMs && dec.snoozedUntilMs > nowMs) {
      snoozedInScope.push(dec);
    } else {
      activeInScope.push(dec);
    }
  }

  sortDecisions(activeInScope);
  snoozedInScope.sort((a, b) => (a.snoozedUntilMs || 0) - (b.snoozedUntilMs || 0));

  const visibleDecisions = includeSnoozed ? sortDecisions([...activeInScope, ...snoozedInScope]) : activeInScope;
  const totalPendingAll = allDecisions.filter((d) => !(d.snoozedUntilMs && d.snoozedUntilMs > nowMs)).length;
  const otherInstancesPendingCount =
    scope === 'current' && currentLead
      ? allDecisions.filter((d) => d.leadName !== currentLead && !(d.snoozedUntilMs && d.snoozedUntilMs > nowMs)).length
      : 0;

  return {
    ok: true,
    nowMs,
    conversationId: conversationId || null,
    currentLead,
    matchSource,
    scope,
    activeLeadFilter,
    panelUrl: panelUrl || null,
    instances: instancesMeta,
    decisions: visibleDecisions,
    snoozedCount: snoozedInScope.length,
    snoozedItems: snoozedInScope.map((d) => ({
      key: d.key,
      leadName: d.leadName,
      decisionId: d.decisionId,
      title: d.title,
      sinceMs: d.sinceMs,
      untilMs: d.snoozedUntilMs,
    })),
    nextSnoozeUntilMs: snoozedInScope.length > 0 ? snoozedInScope[0].snoozedUntilMs : null,
    totalPendingAll,
    otherInstancesPendingCount,
  };
}

function loadDevLeadState(devLeadHome, conversationId, requestedInstance) {
  const scanned = scanDevLeadHome(devLeadHome);
  const instances = scanned.map((inst) => ({
    name: inst.name,
    owner: inst.owner,
    header: inst.header,
    updatedAt: inst.updatedAt,
    pendingCount: inst.parsed.pendingDecisions.length,
    isBound: Boolean(conversationId && inst.owner === conversationId),
    _inst: inst,
  }));

  let matched = null;
  let matchSource = null;

  if (requestedInstance && isValidInstanceName(requestedInstance)) {
    matched = instances.find((item) => item.name === requestedInstance) || null;
    if (matched) matchSource = 'explicit';
  }
  if (!matched && conversationId) {
    matched = instances.find((item) => item.owner === conversationId) || null;
    if (matched) matchSource = 'owner';
  }
  if (!matched && conversationId) {
    const scratchName = readScratchBoundInstance(conversationId);
    if (scratchName) {
      matched = instances.find((item) => item.name === scratchName) || null;
      if (matched) matchSource = 'scratch';
    }
  }

  const publicInstances = instances.map(({ _inst, ...rest }) => rest);
  const state = matched
    ? {
        name: matched.name,
        owner: matched.owner,
        header: matched.header,
        updatedAt: matched.updatedAt,
        raw: matched._inst.raw,
        sections: matched._inst.parsed.sections,
        pendingDecisions: matched._inst.parsed.pendingDecisions,
        decisions: matched._inst.parsed.decisions,
        recentSummaries: readInstanceSummaryList(devLeadHome, matched.name),
      }
    : null;

  return {
    ok: true,
    conversationId: conversationId || null,
    devLeadHome,
    matchedInstance: matched ? matched.name : null,
    matchSource,
    instances: publicInstances,
    state,
  };
}

function execAgentApi(args, { projectId } = {}) {
  return new Promise((resolve, reject) => {
    const exe = (process.env.ANTIGRAVITY_AGENTAPI_EXE || '').trim();
    const file = exe || 'agentapi';
    const execArgs = exe ? ['agentapi', ...args] : args;
    const env = { ...process.env };
    if (projectId) {
      env.ANTIGRAVITY_PROJECT_ID = projectId;
    }

    execFile(
      file,
      execArgs,
      { encoding: 'utf-8', env, timeout: AGENTAPI_TIMEOUT_MS, maxBuffer: 2 * 1024 * 1024 },
      (err, stdout, stderr) => {
        const trimmedOut = (stdout || '').trim();
        const trimmedErr = (stderr || '').trim();
        let parsed = null;
        if (trimmedOut) {
          try {
            parsed = JSON.parse(trimmedOut);
          } catch {
            parsed = null;
          }
        }
        if (err) {
          reject(
            Object.assign(new Error((parsed && parsed.error) || trimmedErr || err.message || 'agentapi failed'), {
              exitCode: typeof err.code === 'number' ? err.code : 1,
              stdout: trimmedOut,
              stderr: trimmedErr,
              parsed,
            }),
          );
          return;
        }
        if (parsed && parsed.error) {
          reject(
            Object.assign(new Error(String(parsed.error)), {
              exitCode: 1,
              stdout: trimmedOut,
              stderr: trimmedErr,
              parsed,
            }),
          );
          return;
        }
        resolve(parsed ?? { raw: trimmedOut });
      },
    );
  });
}

async function resolveProjectIdForConversation(conversationId) {
  try {
    const meta = await execAgentApi(['get-conversation-metadata', conversationId]);
    const pid = meta?.response?.conversationMetadata?.metadata?.projectId;
    return typeof pid === 'string' && pid ? pid : undefined;
  } catch {
    return undefined;
  }
}

export function formatDecisionMessage({ decisionId, title, selectedOption, note }) {
  const opt = String(selectedOption || '').trim();
  const extra = String(note || '').trim();
  if (!opt && !extra) return '';

  const content = opt && extra ? `${opt}；补充：${extra}` : opt || extra;
  const idStr = String(decisionId || '').trim();
  const titleStr = String(title || '').trim();

  let tag = '[拍板]';
  if (idStr && titleStr) {
    tag = `[拍板 ${idStr} · ${titleStr}]`;
  } else if (idStr) {
    tag = `[拍板 ${idStr}]`;
  } else if (titleStr) {
    tag = `[拍板 ${titleStr}]`;
  }
  return `${tag} ${content}`;
}

function readInstanceOwner(devLeadHome, leadName) {
  if (!isValidInstanceName(leadName)) return '';
  const ownerFile = join(devLeadHome, leadName, '.owner');
  if (!existsSync(ownerFile)) return '';
  try {
    return readFileSync(ownerFile, 'utf-8').trim();
  } catch {
    return '';
  }
}

function isWithinDirectory(targetReal, dirReal) {
  const prefix = dirReal.endsWith(sep) ? dirReal : dirReal + sep;
  return targetReal.startsWith(prefix);
}

/**
 * Strictly verify that a requested file for `/api/file?lead=<name>&path=<path>`
 * is either inside `DEV_LEAD_HOME/<lead>/reports/` OR explicitly cited as an
 * evidence path in `DEV_LEAD_HOME/<lead>/state.md`'s current `## 待拍板` section.
 *
 * Returns:
 *   { status: 200, path: realPath, size }
 *   { status: 403, error }
 *   { status: 404, error }
 */
function resolveWhitelistedLeadFile(devLeadHome, leadName, rawPath) {
  if (!isValidInstanceName(leadName)) {
    return { status: 400, error: 'Invalid lead name' };
  }
  if (typeof rawPath !== 'string' || !rawPath.trim() || rawPath.includes('\0')) {
    return { status: 400, error: 'Invalid file path' };
  }

  const instDir = resolvePath(devLeadHome, leadName);
  const reportsDir = join(instDir, 'reports');
  const stateFile = join(instDir, 'state.md');

  let cleanedRaw = rawPath.trim();
  if (cleanedRaw.startsWith('file://')) {
    try {
      cleanedRaw = decodeURIComponent(new URL(cleanedRaw).pathname);
    } catch {
      return { status: 400, error: 'Invalid file URI' };
    }
  }
  let candidate;
  if (cleanedRaw === '~') {
    candidate = homedir();
  } else if (cleanedRaw.startsWith('~/')) {
    candidate = join(homedir(), cleanedRaw.slice(2));
  } else if (isAbsolute(cleanedRaw)) {
    candidate = resolvePath(cleanedRaw);
  } else {
    candidate = resolvePath(instDir, cleanedRaw);
  }

  // Gather whitelisted evidence paths from current state.md ## 待拍板
  const evidenceResolvedPaths = new Set();
  const evidenceRealPaths = new Set();
  if (existsSync(stateFile)) {
    try {
      const rawState = readFileSync(stateFile, 'utf-8');
      const parsed = parseStateMarkdown(rawState, { leadName, leadDir: instDir });
      for (const dec of parsed.decisions) {
        for (const ev of dec.evidences) {
          if (ev.path) {
            const absEv = resolvePath(ev.path);
            evidenceResolvedPaths.add(absEv);
            try {
              if (existsSync(absEv)) {
                evidenceRealPaths.add(realpathSync(absEv));
              }
            } catch {
              // Ignore broken symlink or unreadable file.
            }
          }
        }
      }
    } catch {
      // Ignore unreadable state.md.
    }
  }

  let reportsReal = null;
  if (existsSync(reportsDir)) {
    try {
      reportsReal = realpathSync(reportsDir);
    } catch {
      reportsReal = null;
    }
  }

  // If file does not exist on disk, still distinguish unauthorized traversal (403) vs missing whitelisted file (404).
  if (!existsSync(candidate)) {
    const lexicalReportsAllowed = isWithinDirectory(candidate, reportsDir);
    const lexicalEvidenceAllowed = evidenceResolvedPaths.has(candidate);
    if (!lexicalReportsAllowed && !lexicalEvidenceAllowed) {
      return { status: 403, error: 'Access denied: path outside whitelist' };
    }
    return { status: 404, error: 'File not found' };
  }

  let realTarget;
  let st;
  try {
    realTarget = realpathSync(candidate);
    st = statSync(realTarget);
  } catch {
    return { status: 403, error: 'Access denied' };
  }

  const allowedByReports = Boolean(reportsReal && isWithinDirectory(realTarget, reportsReal));
  const allowedByEvidence = evidenceRealPaths.has(realTarget);

  if (!allowedByReports && !allowedByEvidence) {
    return { status: 403, error: 'Access denied: file not in allowed whitelist' };
  }
  if (!st.isFile()) {
    return { status: 404, error: 'Not a regular file' };
  }

  return { status: 200, path: realTarget, size: st.size };
}

function resolveAllowedMediaFile(devLeadHome, rawPath, conversationId) {
  if (typeof rawPath !== 'string' || !rawPath.trim() || rawPath.includes('\0')) return null;

  const allowedRoots = [];
  if (existsSync(devLeadHome)) {
    try {
      allowedRoots.push(realpathSync(devLeadHome));
    } catch {
      // Ignore missing home.
    }
  }
  if (isValidConvId(conversationId)) {
    for (const appDir of getAppDataDirs()) {
      const convDir = resolvePath(appDir, 'brain', ...conversationId.split('/'));
      if (existsSync(convDir)) {
        try {
          allowedRoots.push(realpathSync(convDir));
        } catch {
          // Ignore unreadable dir.
        }
      }
    }
  }
  if (allowedRoots.length === 0) return null;

  const candidate = isAbsolute(rawPath) ? resolvePath(rawPath) : resolvePath(devLeadHome, rawPath);
  if (!existsSync(candidate)) return null;

  let real;
  let st;
  try {
    real = realpathSync(candidate);
    st = statSync(real);
  } catch {
    return null;
  }
  if (!st.isFile()) return null;

  const withinAllowed = allowedRoots.some((root) => isWithinDirectory(real, root));
  return withinAllowed ? { path: real, size: st.size } : null;
}

function parseByteRange(rangeHeader, totalSize) {
  if (typeof rangeHeader !== 'string' || !rangeHeader.startsWith('bytes=')) return null;
  const spec = rangeHeader.slice('bytes='.length).split(',')[0].trim();
  const match = /^(\d*)-(\d*)$/.exec(spec);
  if (!match) return { invalid: true };
  const [, startStr, endStr] = match;
  if (!startStr && !endStr) return { invalid: true };
  if (totalSize === 0) return { invalid: true };

  let start;
  let end;
  if (!startStr) {
    const suffix = Number.parseInt(endStr, 10);
    if (!Number.isFinite(suffix) || suffix <= 0) return { invalid: true };
    start = Math.max(0, totalSize - suffix);
    end = totalSize - 1;
  } else {
    start = Number.parseInt(startStr, 10);
    end = endStr ? Number.parseInt(endStr, 10) : totalSize - 1;
  }

  if (!Number.isFinite(start) || !Number.isFinite(end) || start < 0 || start >= totalSize || end < start) {
    return { invalid: true };
  }
  end = Math.min(end, totalSize - 1);
  return { start, end };
}

function serveFileWithRange(req, res, filePath, fileSize) {
  const contentType = MIME_TYPES[extname(filePath).toLowerCase()] || 'application/octet-stream';
  const baseHeaders = {
    'Content-Type': contentType,
    'Accept-Ranges': 'bytes',
    'Cache-Control': 'private, no-store',
  };

  const rangeHeader = req.headers.range;
  if (rangeHeader) {
    const parsed = parseByteRange(rangeHeader, fileSize);
    if (!parsed || parsed.invalid) {
      res.writeHead(416, {
        ...baseHeaders,
        'Content-Range': `bytes */${fileSize}`,
      });
      res.end();
      return;
    }
    const { start, end } = parsed;
    const chunkLength = end - start + 1;
    res.writeHead(206, {
      ...baseHeaders,
      'Content-Range': `bytes ${start}-${end}/${fileSize}`,
      'Content-Length': String(chunkLength),
    });
    if (req.method === 'HEAD') {
      res.end();
      return;
    }
    createReadStream(filePath, { start, end }).pipe(res);
    return;
  }

  res.writeHead(200, {
    ...baseHeaders,
    'Content-Length': String(fileSize),
  });
  if (req.method === 'HEAD') {
    res.end();
    return;
  }
  createReadStream(filePath).pipe(res);
}

function writePanelUrlAtomic(devLeadHome, panelUrl) {
  const target = join(devLeadHome, '.panel-url');
  atomicWriteText(target, `${panelUrl}\n`, 0o600);
  return target;
}

function cleanupPanelUrl(panelUrlFile, expectedUrl) {
  if (!panelUrlFile || !expectedUrl) return;
  try {
    if (existsSync(panelUrlFile) && readFileSync(panelUrlFile, 'utf-8').trim() === expectedUrl) {
      unlinkSync(panelUrlFile);
    }
  } catch {
    // Best-effort cleanup on shutdown.
  }
}

function createDirectoryWatcher(devLeadHome, onChange) {
  const watchers = new Map();
  let debounceTimer = null;

  function scheduleEmit(filename) {
    const name = filename ? String(filename) : '';
    if (name && (name.includes('.panel-url') || name.endsWith('.tmp'))) {
      return;
    }
    if (debounceTimer) clearTimeout(debounceTimer);
    debounceTimer = setTimeout(() => {
      debounceTimer = null;
      onChange('fs');
    }, SSE_DEBOUNCE_MS);
  }

  function attachWatchers() {
    if (!existsSync(devLeadHome)) return;

    // Prefer recursive watch on macOS / Windows; fall back to root + per-instance watchers.
    if (!watchers.has('__root__')) {
      try {
        const rootWatcher = watch(devLeadHome, { recursive: true }, (_event, filename) => {
          scheduleEmit(filename);
        });
        rootWatcher.on('error', () => {
          // Ignore transient watch errors.
        });
        watchers.set('__root__', rootWatcher);
        return;
      } catch {
        // Fallback for platforms without recursive fs.watch support.
      }

      try {
        const rootWatcher = watch(devLeadHome, (_event, filename) => {
          attachSubdirWatchers();
          scheduleEmit(filename);
        });
        rootWatcher.on('error', () => {});
        watchers.set('__root__', rootWatcher);
      } catch {
        return;
      }
      attachSubdirWatchers();
    }
  }

  function attachSubdirWatchers() {
    if (!existsSync(devLeadHome)) return;
    try {
      for (const entry of readdirSync(devLeadHome, { withFileTypes: true })) {
        if (!entry.isDirectory() || entry.name.startsWith('.')) continue;
        const subDir = join(devLeadHome, entry.name);
        if (watchers.has(subDir)) continue;
        try {
          const w = watch(subDir, (_event, filename) => scheduleEmit(filename));
          w.on('error', () => {
            watchers.delete(subDir);
          });
          watchers.set(subDir, w);
        } catch {
          // Ignore unwatched subdir.
        }
      }
    } catch {
      // Ignore readdir failure.
    }
  }

  attachWatchers();

  return {
    refresh: attachWatchers,
    close() {
      if (debounceTimer) {
        clearTimeout(debounceTimer);
        debounceTimer = null;
      }
      for (const w of watchers.values()) {
        try {
          w.close();
        } catch {
          // Ignore close errors.
        }
      }
      watchers.clear();
    },
  };
}

export function startServer(options = {}) {
  const devLeadHome = getDevLeadHome(options.devLeadHome);
  const uiToken = options.uiToken ?? process.env.ANTIGRAVITY_SIDECAR_UI_TOKEN ?? '';
  const portEnv = options.port !== undefined ? String(options.port) : (process.env.ANTIGRAVITY_SIDECAR_WEB_PORT || '').trim();
  const requestedPort = portEnv ? Number.parseInt(portEnv, 10) : 0;
  if (!Number.isInteger(requestedPort) || requestedPort < 0 || requestedPort > 65535) {
    throw new Error(`Invalid ANTIGRAVITY_SIDECAR_WEB_PORT: ${portEnv}`);
  }

  const preloadJs = loadPreloadJs();
  const staticFiles = {
    '/': { path: join(__dirname, 'index.html'), type: 'text/html; charset=utf-8' },
    '/index.html': { path: join(__dirname, 'index.html'), type: 'text/html; charset=utf-8' },
    '/styles.css': { path: join(__dirname, 'styles.css'), type: 'text/css; charset=utf-8' },
    '/app.js': { path: join(__dirname, 'app.js'), type: 'application/javascript; charset=utf-8' },
  };

  let actualPort = requestedPort;
  let panelUrl = '';
  let panelUrlFile = '';

  const decideDedupMap = new Map();
  const sseClients = new Set();

  function broadcastDecisionsUpdated(reason = 'update') {
    if (sseClients.size === 0) return;
    const payload = `event: decisions_updated\ndata: ${JSON.stringify({ ts: Date.now(), reason })}\n\n`;
    for (const client of [...sseClients]) {
      try {
        client.write(payload);
      } catch {
        sseClients.delete(client);
      }
    }
  }

  mkdirSync(devLeadHome, { recursive: true });
  const dirWatcher = createDirectoryWatcher(devLeadHome, broadcastDecisionsUpdated);

  const keepaliveTimer = setInterval(() => {
    if (sseClients.size === 0) return;
    for (const client of [...sseClients]) {
      try {
        client.write(': keepalive\n\n');
      } catch {
        sseClients.delete(client);
      }
    }
  }, SSE_KEEPALIVE_MS);
  keepaliveTimer.unref();

  const server = createServer(async (req, res) => {
    try {
      const url = new URL(req.url || '/', `http://${BIND_HOST}:${actualPort || 80}`);
      const pathname = url.pathname;

      if (req.method === 'GET' && pathname === '/health') {
        sendJson(res, 200, {
          ok: true,
          service: SERVICE_NAME,
          version: SERVICE_VERSION,
          port: actualPort,
          pid: process.pid,
          devLeadHome,
          tokenRequired: Boolean(uiToken),
          uptimeMs: Date.now() - START_TIME,
        });
        return;
      }

      if (req.method === 'GET' && pathname === '/favicon.svg') {
        const svg =
          '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48" fill="none">' +
          '<rect width="48" height="48" rx="12" fill="#17181b"/>' +
          '<path d="M12 22L15 11.5L21 17.2H27L33 11.5L36 22V28.5C36 34.4 30.8 38 24 38C17.2 38 12 34.4 12 28.5V22Z" stroke="#c8b89d" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>' +
          '<path d="M19.2 26.8L22.5 30L29.2 23.3" stroke="#c8b89d" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>' +
          '</svg>';
        res.writeHead(200, {
          'Content-Type': 'image/svg+xml; charset=utf-8',
          'Cache-Control': 'public, max-age=3600',
        });
        res.end(svg);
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
        });
        res.end(preloadJs);
        return;
      }

      if (req.method === 'GET' && Object.hasOwn(staticFiles, pathname)) {
        const asset = staticFiles[pathname];
        const content = readFileSync(asset.path, 'utf-8');
        res.writeHead(200, {
          'Content-Type': asset.type,
          'Cache-Control': 'no-store',
        });
        res.end(content);
        return;
      }

      const isProtectedRoute = pathname.startsWith('/api/') || pathname.startsWith('/_sidecar/');
      if (isProtectedRoute && !validateToken(req, url, uiToken)) {
        sendJson(res, 401, { ok: false, error: 'unauthorized' });
        return;
      }

      if (req.method === 'GET' && pathname === '/api/decisions') {
        const convId = url.searchParams.get('conversationId') || process.env.ANTIGRAVITY_CONVERSATION_ID || '';
        const scopeParam = url.searchParams.get('scope') || '';
        const leadParam = url.searchParams.get('lead') || '';
        const includeSnoozedParam = url.searchParams.get('includeSnoozed') || '0';
        const includeSnoozed = includeSnoozedParam === '1' || includeSnoozedParam === 'true';

        sendJson(
          res,
          200,
          buildDecisionsResponse(devLeadHome, {
            conversationId: convId,
            scopeParam,
            leadParam,
            includeSnoozed,
            panelUrl,
          }),
        );
        return;
      }

      if (req.method === 'GET' && pathname === '/api/events') {
        dirWatcher.refresh();
        res.writeHead(200, {
          'Content-Type': 'text/event-stream; charset=utf-8',
          'Cache-Control': 'no-cache, no-transform',
          Connection: 'keep-alive',
          'X-Accel-Buffering': 'no',
        });
        res.write(`event: connected\ndata: ${JSON.stringify({ ok: true, ts: Date.now() })}\n\n`);
        sseClients.add(res);
        req.on('close', () => {
          sseClients.delete(res);
        });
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
        const map = loadSnoozeMap(devLeadHome, nowMs);
        map[key] = {
          untilMs,
          createdAtMs: nowMs,
          leadName: leadName || key.split('::')[0] || '',
          decisionId: decisionId || key.split('::').slice(1).join('::') || '',
          duration: String(body.duration || 'custom'),
        };
        saveSnoozeMap(devLeadHome, map);
        broadcastDecisionsUpdated('snooze');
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
        broadcastDecisionsUpdated('unsnooze');
        sendJson(res, 200, { ok: true, restoredCount });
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
        if (leadName) {
          if (!isValidInstanceName(leadName)) {
            sendJson(res, 400, { ok: false, error: 'Invalid leadName' });
            return;
          }
          conversationId = readInstanceOwner(devLeadHome, leadName);
        }
        if (!conversationId) {
          conversationId = String(body.conversationId || process.env.ANTIGRAVITY_CONVERSATION_ID || '').trim();
        }
        if (!isValidConvId(conversationId)) {
          sendJson(res, 400, { ok: false, error: 'Missing or invalid target conversationId' });
          return;
        }
        if (model && !MODEL_RE.test(model)) {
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
        const dedupKey = leadName && decisionId ? `${leadName}::${decisionId}` : `${conversationId}::${finalMessage}`;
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

        const projectId =
          (typeof body.projectId === 'string' && body.projectId.trim()) ||
          (await resolveProjectIdForConversation(conversationId));

        const args = ['send-message'];
        if (asUser) {
          args.push('--as-user');
          if (model) args.push(`--model=${model}`);
        } else if (title) {
          args.push(`--title=${title}`);
        }
        args.push(conversationId, finalMessage);

        try {
          const result = await execAgentApi(args, { projectId });
          // Clean up any existing snooze entry for this decision
          if (leadName && decisionId) {
            const snoozeKey = `${leadName}::${decisionId}`;
            const map = loadSnoozeMap(devLeadHome, Date.now());
            if (Object.hasOwn(map, snoozeKey)) {
              delete map[snoozeKey];
              saveSnoozeMap(devLeadHome, map);
            }
          }
          sendJson(res, 200, {
            ok: true,
            conversationId,
            leadName: leadName || null,
            decisionId: decisionId || null,
            message: finalMessage,
            asUser,
            projectId: projectId || null,
            result,
          });
        } catch (err) {
          decideDedupMap.delete(dedupKey);
          sendJson(res, 502, {
            ok: false,
            error: err.message || 'agentapi send-message failed',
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
  });

  function shutdown() {
    clearInterval(keepaliveTimer);
    dirWatcher.close();
    for (const client of [...sseClients]) {
      try {
        client.end();
      } catch {
        // Ignore already-closed SSE responses.
      }
    }
    sseClients.clear();
    cleanupPanelUrl(panelUrlFile, panelUrl);
    server.close(() => {
      if (options.exitOnShutdown !== false) process.exit(0);
    });
    if (options.exitOnShutdown !== false) {
      setTimeout(() => process.exit(0), 2000).unref();
    }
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

  return { server, shutdown, getPanelUrl: () => panelUrl };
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
