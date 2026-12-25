/**
 * HTTP Security & File Serving Layer — Constant-time token validation
 * (Header / HttpOnly Cookie / Query), strict file whitelist (reports/ +
 * SQLite-backed decision evidence paths), hardened media checks, SVG
 * sandbox CSP, and crash-safe HTTP Byte-Range (206/416) streaming.
 */

import { timingSafeEqual } from 'node:crypto';
import { createReadStream, existsSync, realpathSync, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { extname, isAbsolute, join, relative, resolve as resolvePath, sep } from 'node:path';
import { fileURLToPath } from 'node:url';
import { getAppDataDirs, isValidConvId, isValidInstanceName } from '../infra/runtime-utils.mjs';

export const AUTH_COOKIE_NAME = 'dev_lead_sidecar_token';
export const MAX_JSON_BODY_BYTES = 64 * 1024;

export const MIME_TYPES = {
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

const LEGACY_MEDIA_EXTS = new Set(['.mp4', '.mov', '.webm', '.m4v', '.png', '.jpg', '.jpeg', '.webp', '.gif', '.svg']);

export function safeTokenEqual(expected, provided) {
  if (typeof expected !== 'string' || typeof provided !== 'string') return false;
  const a = Buffer.from(expected, 'utf-8');
  const b = Buffer.from(provided, 'utf-8');
  if (a.length !== b.length) return false;
  return timingSafeEqual(a, b);
}

export function parseCookies(cookieHeader) {
  const out = {};
  if (typeof cookieHeader !== 'string' || !cookieHeader) return out;
  for (const part of cookieHeader.split(';')) {
    const eqIdx = part.indexOf('=');
    if (eqIdx <= 0) continue;
    const key = part.slice(0, eqIdx).trim();
    const rawVal = part.slice(eqIdx + 1).trim();
    if (!key) continue;
    try {
      out[key] = decodeURIComponent(rawVal);
    } catch {
      out[key] = rawVal;
    }
  }
  return out;
}

export function buildAuthCookieHeader(token) {
  return `${AUTH_COOKIE_NAME}=${encodeURIComponent(token)}; HttpOnly; SameSite=Strict; Path=/`;
}

export function validateToken(req, url, expectedToken) {
  if (!expectedToken) return true;
  const headerVal = req.headers['x-sidecar-token'];
  if (typeof headerVal === 'string' && headerVal && safeTokenEqual(expectedToken, headerVal)) {
    return true;
  }
  const cookies = parseCookies(req.headers.cookie);
  const cookieVal = cookies[AUTH_COOKIE_NAME];
  if (typeof cookieVal === 'string' && cookieVal && safeTokenEqual(expectedToken, cookieVal)) {
    return true;
  }
  const queryVal = url.searchParams.get('token') || '';
  if (queryVal && safeTokenEqual(expectedToken, queryVal)) {
    return true;
  }
  return false;
}

export function readJsonBody(req, maxBytes = MAX_JSON_BODY_BYTES) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    let settled = false;
    req.on('data', (chunk) => {
      if (settled) return;
      total += chunk.length;
      if (total > maxBytes) {
        settled = true;
        reject(Object.assign(new Error('Request body too large'), { statusCode: 413 }));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => {
      if (settled) return;
      settled = true;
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
    req.on('error', (err) => {
      if (settled) return;
      settled = true;
      reject(err);
    });
  });
}

export function sendJson(res, status, obj, extraHeaders = {}) {
  const payload = JSON.stringify(obj);
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    ...extraHeaders,
  });
  res.end(payload);
}

const normPathKey = (p) => (process.platform === 'win32' ? String(p).toLowerCase() : String(p));
const canonicalRealpath = (p) => (typeof realpathSync.native === 'function' ? realpathSync.native(p) : realpathSync(p));

function isWithinDirectory(targetReal, dirReal) {
  const dirKey = normPathKey(dirReal);
  const prefix = dirKey.endsWith(sep) ? dirKey : dirKey + sep;
  return normPathKey(targetReal).startsWith(prefix);
}

function hasHiddenRelativeSegment(targetPath, rootDir) {
  const rel = relative(rootDir, targetPath);
  if (!rel || rel.startsWith('..')) return true;
  return rel.split(sep).some((seg) => seg.startsWith('.'));
}

async function loadEvidencePathSets(getEvidencePaths, leadName) {
  const resolvedSet = new Set();
  const realSet = new Set();
  if (typeof getEvidencePaths !== 'function') {
    return { resolvedSet, realSet };
  }
  try {
    const rawPaths = await getEvidencePaths(leadName);
    for (const p of Array.isArray(rawPaths) ? rawPaths : []) {
      if (typeof p !== 'string' || !p.trim()) continue;
      const absEv = resolvePath(p.trim());
      resolvedSet.add(normPathKey(absEv));
      try {
        if (existsSync(absEv)) {
          realSet.add(normPathKey(canonicalRealpath(absEv)));
        }
      } catch {
        // Ignore broken symlink or unreadable evidence path.
      }
    }
  } catch {
    // Fail closed if kernel evidence lookup fails.
  }
  return { resolvedSet, realSet };
}

/**
 * Strictly verify that a requested file for `/api/file?lead=<name>&path=<path>`
 * is either a non-hidden file inside `DEV_LEAD_HOME/<lead>/reports/` OR explicitly
 * cited as an evidence path on one of the lead's pending decisions in SQLite.
 */
export async function resolveWhitelistedLeadFile(devLeadHome, leadName, rawPath, { getEvidencePaths } = {}) {
  if (!isValidInstanceName(leadName)) {
    return { status: 400, error: 'Invalid lead name' };
  }
  if (typeof rawPath !== 'string' || !rawPath.trim() || rawPath.includes('\0')) {
    return { status: 400, error: 'Invalid file path' };
  }

  const instDir = resolvePath(devLeadHome, leadName);
  const reportsDir = join(instDir, 'reports');

  let cleanedRaw = rawPath.trim();
  if (cleanedRaw.startsWith('file://')) {
    try {
      cleanedRaw = fileURLToPath(cleanedRaw);
    } catch {
      return { status: 400, error: 'Invalid file URI' };
    }
  }

  let candidate;
  if (cleanedRaw === '~') {
    candidate = homedir();
  } else if (cleanedRaw.startsWith('~/') || cleanedRaw.startsWith('~\\')) {
    candidate = join(homedir(), cleanedRaw.slice(2));
  } else if (isAbsolute(cleanedRaw)) {
    candidate = resolvePath(cleanedRaw);
  } else {
    candidate = resolvePath(instDir, cleanedRaw);
  }

  let reportsReal = null;
  if (existsSync(reportsDir)) {
    try {
      reportsReal = canonicalRealpath(reportsDir);
    } catch {
      reportsReal = null;
    }
  }

  // Distinguish unauthorized traversal (403) vs missing whitelisted file (404).
  if (!existsSync(candidate)) {
    const lexicalReportsAllowed =
      isWithinDirectory(candidate, reportsDir) && !hasHiddenRelativeSegment(candidate, reportsDir);
    if (lexicalReportsAllowed) {
      return { status: 404, error: 'File not found' };
    }
    const { resolvedSet } = await loadEvidencePathSets(getEvidencePaths, leadName);
    if (resolvedSet.has(normPathKey(candidate))) {
      return { status: 404, error: 'File not found' };
    }
    return { status: 403, error: 'Access denied: path outside whitelist' };
  }

  let realTarget;
  let st;
  try {
    realTarget = canonicalRealpath(candidate);
    st = statSync(realTarget);
  } catch {
    return { status: 403, error: 'Access denied' };
  }

  const allowedByReports = Boolean(
    reportsReal &&
      isWithinDirectory(realTarget, reportsReal) &&
      !hasHiddenRelativeSegment(realTarget, reportsReal),
  );
  if (allowedByReports) {
    if (!st.isFile()) return { status: 404, error: 'Not a regular file' };
    return { status: 200, path: realTarget, size: st.size };
  }

  const { realSet } = await loadEvidencePathSets(getEvidencePaths, leadName);
  if (!realSet.has(normPathKey(realTarget))) {
    return { status: 403, error: 'Access denied: file not in allowed whitelist' };
  }
  if (!st.isFile()) {
    return { status: 404, error: 'Not a regular file' };
  }
  return { status: 200, path: realTarget, size: st.size };
}

/**
 * Hardened legacy `/api/media` resolver: restricts access strictly to media
 * extensions (video/image) and blocks dotfiles/hidden metadata files.
 */
export function resolveAllowedMediaFile(devLeadHome, rawPath, conversationId) {
  if (typeof rawPath !== 'string' || !rawPath.trim() || rawPath.includes('\0')) return null;

  const allowedRoots = [];
  if (existsSync(devLeadHome)) {
    try {
      allowedRoots.push(canonicalRealpath(devLeadHome));
    } catch {
      // Ignore missing home.
    }
  }
  if (isValidConvId(conversationId)) {
    for (const appDir of getAppDataDirs()) {
      const convDir = resolvePath(appDir, 'brain', ...conversationId.split('/'));
      if (existsSync(convDir)) {
        try {
          allowedRoots.push(canonicalRealpath(convDir));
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
    real = canonicalRealpath(candidate);
    st = statSync(real);
  } catch {
    return null;
  }
  if (!st.isFile()) return null;

  const ext = extname(real).toLowerCase();
  if (!LEGACY_MEDIA_EXTS.has(ext)) return null;

  const matchedRoot = allowedRoots.find((root) => isWithinDirectory(real, root));
  if (!matchedRoot) return null;
  if (hasHiddenRelativeSegment(real, matchedRoot)) return null;

  return { path: real, size: st.size };
}

export function parseByteRange(rangeHeader, totalSize) {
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

function pipeStreamSafely(stream, res) {
  stream.on('error', () => {
    if (!res.headersSent) {
      sendJson(res, 404, { ok: false, error: 'Unable to read file' });
    } else if (!res.destroyed) {
      res.destroy();
    }
  });
  res.on('close', () => {
    if (!stream.destroyed) stream.destroy();
  });
  stream.pipe(res);
}

export function serveFileWithRange(req, res, filePath, fileSize) {
  const ext = extname(filePath).toLowerCase();
  const contentType = MIME_TYPES[ext] || 'application/octet-stream';
  const baseHeaders = {
    'Content-Type': contentType,
    'Accept-Ranges': 'bytes',
    'Cache-Control': 'private, no-store',
    'X-Content-Type-Options': 'nosniff',
  };
  if (ext === '.svg') {
    baseHeaders['Content-Security-Policy'] = "default-src 'none'; sandbox";
  }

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
    pipeStreamSafely(createReadStream(filePath, { start, end }), res);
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
  pipeStreamSafely(createReadStream(filePath), res);
}
