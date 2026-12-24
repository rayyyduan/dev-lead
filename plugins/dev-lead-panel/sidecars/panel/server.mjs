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
import { timingSafeEqual } from 'node:crypto';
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
  writeFileSync,
} from 'node:fs';
import { createServer } from 'node:http';
import { homedir } from 'node:os';
import { basename, dirname, extname, isAbsolute, join, resolve as resolvePath, sep } from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const BIND_HOST = '127.0.0.1';
const SERVICE_NAME = 'dev-lead-panel';
const SERVICE_VERSION = '0.1.0';
const MAX_JSON_BODY_BYTES = 64 * 1024;
const AGENTAPI_TIMEOUT_MS = 15_000;
const START_TIME = Date.now();

const CONV_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._/-]{3,127}$/;
const INSTANCE_NAME_RE = /^[^\s/\\.][^\s/\\]{0,47}$/;
const MODEL_RE = /^[A-Za-z0-9._:-]{1,64}$/;

const MIME_TYPES = {
  '.mp4': 'video/mp4',
  '.mov': 'video/quicktime',
  '.webm': 'video/webm',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.webp': 'image/webp',
  '.gif': 'image/gif',
  '.svg': 'image/svg+xml',
  '.md': 'text/markdown; charset=utf-8',
  '.txt': 'text/plain; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.html': 'text/html; charset=utf-8',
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
    },
  };
})();
`;

function getDevLeadHome() {
  const override = (process.env.DEV_LEAD_HOME || '').trim();
  if (override) {
    if (override === '~') return homedir();
    if (override.startsWith('~/')) return join(homedir(), override.slice(2));
    return resolvePath(override);
  }
  return join(homedir(), '.local', 'share', 'dev-lead');
}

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

function parseStateMarkdown(text) {
  const sections = {};
  let currentSection = '';
  let header = '';
  let updatedAt = '';

  for (const rawLine of text.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!currentSection) {
      const hMatch = /^专属前缀[:：]\s*(.+)$/.exec(line);
      if (hMatch) header = hMatch[1].trim();
      const uMatch = /^更新时间[:：]\s*(.+)$/.exec(line);
      if (uMatch) updatedAt = uMatch[1].trim();
    }
    const secMatch = /^##\s+(.+)$/.exec(line);
    if (secMatch) {
      currentSection = secMatch[1].trim();
      if (!sections[currentSection]) sections[currentSection] = [];
      continue;
    }
    if (currentSection && line) {
      sections[currentSection].push(rawLine);
    }
  }

  const pendingRaw = sections['待拍板'] || [];
  const pendingDecisions = pendingRaw
    .map((line) => line.replace(/^\s*[-*]\s*/, '').trim())
    .filter((item) => item && item !== '（无）' && item !== '(无)' && item !== '无');

  return { header, updatedAt, sections, pendingDecisions };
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

function loadDevLeadState(devLeadHome, conversationId, requestedInstance) {
  const instances = [];
  if (existsSync(devLeadHome)) {
    for (const entry of readdirSync(devLeadHome, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name))) {
      if (!entry.isDirectory() || entry.name.startsWith('.')) continue;
      const instDir = join(devLeadHome, entry.name);
      const stateFile = join(instDir, 'state.md');
      if (!existsSync(stateFile)) continue;
      let owner = '';
      try {
        const ownerFile = join(instDir, '.owner');
        if (existsSync(ownerFile)) owner = readFileSync(ownerFile, 'utf-8').trim();
      } catch {
        owner = '';
      }
      let raw = '';
      try {
        raw = readFileSync(stateFile, 'utf-8');
      } catch {
        raw = '';
      }
      const parsed = parseStateMarkdown(raw);
      instances.push({
        name: entry.name,
        owner,
        header: parsed.header,
        updatedAt: parsed.updatedAt,
        pendingCount: parsed.pendingDecisions.length,
        isBound: Boolean(conversationId && owner === conversationId),
        _raw: raw,
        _parsed: parsed,
      });
    }
  }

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

  const publicInstances = instances.map(({ _raw, _parsed, ...rest }) => rest);
  const state = matched
    ? {
        name: matched.name,
        owner: matched.owner,
        header: matched._parsed.header,
        updatedAt: matched._parsed.updatedAt,
        raw: matched._raw,
        sections: matched._parsed.sections,
        pendingDecisions: matched._parsed.pendingDecisions,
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

    execFile(file, execArgs, { encoding: 'utf-8', env, timeout: AGENTAPI_TIMEOUT_MS, maxBuffer: 2 * 1024 * 1024 }, (err, stdout, stderr) => {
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
          Object.assign(
            new Error((parsed && parsed.error) || trimmedErr || err.message || 'agentapi failed'),
            {
              exitCode: typeof err.code === 'number' ? err.code : 1,
              stdout: trimmedOut,
              stderr: trimmedErr,
              parsed,
            },
          ),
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
    });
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

  const withinAllowed = allowedRoots.some((root) => {
    const prefix = root.endsWith(sep) ? root : root + sep;
    return real.startsWith(prefix);
  });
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

function handleMediaRequest(req, res, url, devLeadHome) {
  const rawPath = url.searchParams.get('path') || '';
  const convId = url.searchParams.get('conversationId') || '';
  const media = resolveAllowedMediaFile(devLeadHome, rawPath, convId);
  if (!media) {
    sendJson(res, 404, { ok: false, error: 'Media file not found or outside allowed directory' });
    return;
  }

  const contentType = MIME_TYPES[extname(media.path).toLowerCase()] || 'application/octet-stream';
  const baseHeaders = {
    'Content-Type': contentType,
    'Accept-Ranges': 'bytes',
    'Cache-Control': 'private, no-store',
  };

  const rangeHeader = req.headers.range;
  if (rangeHeader) {
    const parsed = parseByteRange(rangeHeader, media.size);
    if (!parsed || parsed.invalid) {
      res.writeHead(416, {
        ...baseHeaders,
        'Content-Range': `bytes */${media.size}`,
      });
      res.end();
      return;
    }
    const { start, end } = parsed;
    const chunkLength = end - start + 1;
    res.writeHead(206, {
      ...baseHeaders,
      'Content-Range': `bytes ${start}-${end}/${media.size}`,
      'Content-Length': String(chunkLength),
    });
    if (req.method === 'HEAD') {
      res.end();
      return;
    }
    createReadStream(media.path, { start, end }).pipe(res);
    return;
  }

  res.writeHead(200, {
    ...baseHeaders,
    'Content-Length': String(media.size),
  });
  if (req.method === 'HEAD') {
    res.end();
    return;
  }
  createReadStream(media.path).pipe(res);
}

function writePanelUrlAtomic(devLeadHome, panelUrl) {
  mkdirSync(devLeadHome, { recursive: true });
  const target = join(devLeadHome, '.panel-url');
  const tmp = join(devLeadHome, `.panel-url.${process.pid}.tmp`);
  writeFileSync(tmp, `${panelUrl}\n`, { encoding: 'utf-8', mode: 0o600 });
  renameSync(tmp, target);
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

function startServer() {
  const devLeadHome = getDevLeadHome();
  const uiToken = process.env.ANTIGRAVITY_SIDECAR_UI_TOKEN || '';
  const portEnv = (process.env.ANTIGRAVITY_SIDECAR_WEB_PORT || '').trim();
  const requestedPort = portEnv ? Number.parseInt(portEnv, 10) : 0;
  if (!Number.isInteger(requestedPort) || requestedPort < 0 || requestedPort > 65535) {
    throw new Error(`Invalid ANTIGRAVITY_SIDECAR_WEB_PORT: ${portEnv}`);
  }

  const preloadJs = loadPreloadJs();
  const indexHtmlPath = join(__dirname, 'index.html');
  let actualPort = requestedPort;
  let panelUrl = '';
  let panelUrlFile = '';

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

      if (req.method === 'GET' && pathname === '/preload.js') {
        res.writeHead(200, {
          'Content-Type': 'application/javascript; charset=utf-8',
          'Cache-Control': 'no-store',
        });
        res.end(preloadJs);
        return;
      }

      if (req.method === 'GET' && (pathname === '/' || pathname === '/index.html')) {
        const html = readFileSync(indexHtmlPath, 'utf-8');
        res.writeHead(200, {
          'Content-Type': 'text/html; charset=utf-8',
          'Cache-Control': 'no-store',
        });
        res.end(html);
        return;
      }

      const isProtectedRoute = pathname.startsWith('/api/') || pathname.startsWith('/_sidecar/');
      if (isProtectedRoute && !validateToken(req, url, uiToken)) {
        sendJson(res, 401, { ok: false, error: 'unauthorized' });
        return;
      }

      if (req.method === 'GET' && pathname === '/api/state') {
        const convId = url.searchParams.get('conversationId') || process.env.ANTIGRAVITY_CONVERSATION_ID || '';
        const requestedInstance = url.searchParams.get('instance') || '';
        sendJson(res, 200, loadDevLeadState(devLeadHome, convId, requestedInstance));
        return;
      }

      if ((req.method === 'GET' || req.method === 'HEAD') && pathname === '/api/media') {
        handleMediaRequest(req, res, url, devLeadHome);
        return;
      }

      if (req.method === 'POST' && pathname === '/api/decide') {
        const body = await readJsonBody(req);
        const conversationId = String(body.conversationId || process.env.ANTIGRAVITY_CONVERSATION_ID || '').trim();
        const message = String(body.message || '').trim();
        const model = typeof body.model === 'string' && body.model.trim() ? body.model.trim() : '';
        const asUser = body.asUser !== false;

        if (!isValidConvId(conversationId)) {
          sendJson(res, 400, { ok: false, error: 'Missing or invalid conversationId' });
          return;
        }
        if (!message) {
          sendJson(res, 400, { ok: false, error: 'Message must not be empty' });
          return;
        }
        if (model && !MODEL_RE.test(model)) {
          sendJson(res, 400, { ok: false, error: 'Invalid model identifier' });
          return;
        }

        const projectId =
          (typeof body.projectId === 'string' && body.projectId.trim()) ||
          (await resolveProjectIdForConversation(conversationId));

        const args = ['send-message'];
        if (asUser) {
          args.push('--as-user');
          if (model) args.push(`--model=${model}`);
        } else if (typeof body.title === 'string' && body.title.trim()) {
          args.push(`--title=${body.title.trim()}`);
        }
        args.push(conversationId, message);

        try {
          const result = await execAgentApi(args, { projectId });
          sendJson(res, 200, { ok: true, conversationId, asUser, projectId: projectId || null, result });
        } catch (err) {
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

  server.listen(requestedPort, BIND_HOST, () => {
    const addr = server.address();
    actualPort = typeof addr === 'object' && addr ? addr.port : requestedPort;
    panelUrl = `http://${BIND_HOST}:${actualPort}`;
    try {
      panelUrlFile = writePanelUrlAtomic(devLeadHome, panelUrl);
    } catch (err) {
      console.error(`[${SERVICE_NAME}] failed to write .panel-url: ${err.message}`);
    }
    console.log(`[${SERVICE_NAME}] listening on ${panelUrl}`);
  });

  const shutdown = () => {
    cleanupPanelUrl(panelUrlFile, panelUrl);
    server.close(() => process.exit(0));
    setTimeout(() => process.exit(0), 2000).unref();
  };
  process.on('SIGINT', shutdown);
  process.on('SIGTERM', shutdown);
}

startServer();
