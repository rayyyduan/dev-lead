/**
 * Infrastructure Layer — Local loopback IPC client for `wb-wecom` (`/v1/send/report`).
 *
 * Reads `wecom.json` on demand (never caches or logs `ipc_token`), enforces
 * loopback-only `ipc_host`, and sends directly over `node:http` with `agent: false`
 * so system HTTP proxies never hijack `127.0.0.1:18791`.
 */

import { existsSync, readFileSync } from 'node:fs';
import { request as httpRequest } from 'node:http';
import { homedir } from 'node:os';
import { join } from 'node:path';

const DEFAULT_IPC_HOST = '127.0.0.1';
const DEFAULT_IPC_PORT = 18791;
const DEFAULT_TIMEOUT_MS = 10_000;
const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '::1', '[::1]']);

export function isLoopbackHost(host) {
  const normalized = String(host || '').trim().toLowerCase();
  return LOOPBACK_HOSTS.has(normalized);
}

export function redactSecret(message, secret) {
  const text = String(message || '');
  if (!secret || typeof secret !== 'string') return text;
  return text.split(secret).join('[REDACTED]');
}

export function resolveWecomConfigPath({ configPath = '', env = process.env } = {}) {
  const explicit = String(configPath || env?.DEV_LEAD_WECOM_CONFIG || '').trim();
  if (explicit) return explicit;
  const dir = String(env?.WB_WECOM_CONFIG_DIR || '').trim();
  if (dir) return join(dir, 'wecom.json');
  return join(homedir(), '.config', 'workbuddy-app-tools', 'wecom.json');
}

export function loadWecomIpcConfig({ configPath = '', env = process.env } = {}) {
  const path = resolveWecomConfigPath({ configPath, env });
  if (!existsSync(path)) {
    throw new Error(`wecom config not found: ${path}`);
  }
  let parsed;
  try {
    parsed = JSON.parse(readFileSync(path, 'utf-8'));
  } catch (err) {
    throw new Error(`failed to parse wecom config: ${err.message}`);
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error('invalid wecom config object');
  }

  const host = String(parsed.ipc_host || DEFAULT_IPC_HOST).trim();
  if (!isLoopbackHost(host)) {
    throw new Error(`refusing non-loopback ipc_host: ${host}`);
  }
  const port = Number(parsed.ipc_port ?? DEFAULT_IPC_PORT);
  if (!Number.isInteger(port) || port <= 0 || port > 65535) {
    throw new Error(`invalid ipc_port: ${parsed.ipc_port}`);
  }
  const token = String(parsed.ipc_token || '').trim();
  if (!token) {
    throw new Error('wecom ipc_token is missing');
  }

  return {
    configPath: path,
    host: host === '[::1]' ? '::1' : host,
    port,
    token,
  };
}

export function sendWecomMarkdownReport({
  markdown,
  source = 'dev-lead-bridge',
  dedupeKey = '',
  configPath = '',
  env = process.env,
  timeoutMs = DEFAULT_TIMEOUT_MS,
} = {}) {
  const content = String(markdown || '').trim();
  if (!content) {
    return Promise.reject(new Error('markdown content is required'));
  }

  let cfg;
  try {
    cfg = loadWecomIpcConfig({ configPath, env });
  } catch (err) {
    return Promise.reject(err);
  }

  const bodyObj = {
    format: 'markdown',
    markdown: content,
    source: String(source || 'dev-lead-bridge'),
  };
  if (dedupeKey) {
    bodyObj.dedupe_key = String(dedupeKey);
  }
  const payload = JSON.stringify(bodyObj);

  return new Promise((resolve, reject) => {
    let settled = false;
    const done = (fn, val) => {
      if (settled) return;
      settled = true;
      fn(val);
    };

    const req = httpRequest(
      {
        hostname: cfg.host,
        port: cfg.port,
        path: '/v1/send/report',
        method: 'POST',
        agent: false,
        headers: {
          'Content-Type': 'application/json',
          'Authorization': `Bearer ${cfg.token}`,
          'Content-Length': String(Buffer.byteLength(payload)),
        },
      },
      (res) => {
        const chunks = [];
        res.on('data', (chunk) => chunks.push(chunk));
        res.on('end', () => {
          const text = Buffer.concat(chunks).toString('utf-8').trim();
          const status = res.statusCode || 0;
          let json = null;
          try { json = text ? JSON.parse(text) : null; } catch { json = null; }
          if (status < 200 || status >= 300) {
            const detail = redactSecret(json?.error || text.slice(0, 200) || res.statusMessage || 'error', cfg.token);
            done(reject, Object.assign(new Error(`wb-wecom IPC HTTP ${status}: ${detail}`), { statusCode: status }));
            return;
          }
          done(resolve, { ok: true, statusCode: status, body: json ?? { raw: text } });
        });
      },
    );

    req.setTimeout(Math.max(500, Number(timeoutMs) || DEFAULT_TIMEOUT_MS), () => {
      req.destroy(new Error('wb-wecom IPC request timed out'));
    });

    req.on('error', (err) => {
      done(reject, new Error(redactSecret(err?.message || 'wb-wecom IPC unreachable', cfg.token)));
    });

    req.write(payload);
    req.end();
  });
}
