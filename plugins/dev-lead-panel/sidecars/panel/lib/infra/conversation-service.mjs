/**
 * Infrastructure Layer — Antigravity `ConversationService/GetConversation` client.
 *
 * Calls Connect HTTP+JSON directly over Node's `http`/`https` (bypassing system
 * HTTP proxies) with strict timeout and graceful degradation when host env vars
 * are absent. Never exposes `ANTIGRAVITY_CSRF_TOKEN` in errors or return values.
 */

import { request as httpRequest } from 'node:http';
import { request as httpsRequest } from 'node:https';

const CONVERSATION_SERVICE_PATH = '/product.v1.ConversationService/GetConversation';
const DEFAULT_TIMEOUT_MS = 3_000;

function redactToken(text, token) {
  const raw = String(text || '');
  if (!token) return raw;
  return raw.split(token).join('[REDACTED]');
}

function resolveServiceUrl(lsAddress) {
  const trimmed = String(lsAddress || '').trim().replace(/\/+$/, '');
  if (!trimmed) return null;
  const withScheme = /^https?:\/\//i.test(trimmed) ? trimmed : `http://${trimmed}`;
  try {
    return new URL(CONVERSATION_SERVICE_PATH, `${withScheme}/`);
  } catch {
    return null;
  }
}

export function getConversationState(
  conversationId,
  {
    lsAddress,
    csrfToken,
    env = process.env,
    timeoutMs = DEFAULT_TIMEOUT_MS,
    signal,
  } = {},
) {
  const addr = String(lsAddress ?? env?.ANTIGRAVITY_LS_ADDRESS ?? '').trim();
  const token = String(csrfToken ?? env?.ANTIGRAVITY_CSRF_TOKEN ?? '').trim();
  if (!addr) {
    return Promise.resolve({
      ok: false,
      available: false,
      runState: '',
      updateTime: '',
      error: 'ANTIGRAVITY_LS_ADDRESS is not configured',
    });
  }

  const url = resolveServiceUrl(addr);
  if (!url) {
    return Promise.resolve({
      ok: false,
      available: false,
      runState: '',
      updateTime: '',
      error: 'Invalid ANTIGRAVITY_LS_ADDRESS',
    });
  }

  const body = JSON.stringify({ conversationId: String(conversationId || '').trim() });
  const headers = {
    'Content-Type': 'application/json',
    'Connect-Protocol-Version': '1',
    'Content-Length': String(Buffer.byteLength(body)),
  };
  if (token) {
    headers['x-antigravity-csrf-token'] = token;
  }

  const transport = url.protocol === 'https:' ? httpsRequest : httpRequest;

  return new Promise((resolve) => {
    let settled = false;
    const finish = (result) => {
      if (settled) return;
      settled = true;
      if (signal) signal.removeEventListener('abort', onAbort);
      resolve(result);
    };

    const req = transport(
      {
        hostname: url.hostname,
        port: url.port || (url.protocol === 'https:' ? 443 : 80),
        path: `${url.pathname}${url.search}`,
        method: 'POST',
        headers,
        agent: false,
      },
      (res) => {
        const chunks = [];
        res.on('data', (chunk) => chunks.push(chunk));
        res.on('end', () => {
          const text = Buffer.concat(chunks).toString('utf-8').trim();
          const status = res.statusCode || 0;
          if (status < 200 || status >= 300) {
            finish({
              ok: false,
              available: true,
              statusCode: status,
              runState: '',
              updateTime: '',
              error: redactToken(`HTTP ${status}: ${text.slice(0, 200) || res.statusMessage || 'error'}`, token),
            });
            return;
          }
          try {
            const parsed = text ? JSON.parse(text) : {};
            const state = parsed?.state || parsed?.conversation?.state || {};
            finish({
              ok: true,
              available: true,
              statusCode: status,
              runState: typeof state.runState === 'string' ? state.runState.trim() : '',
              updateTime: typeof state.updateTime === 'string' ? state.updateTime.trim() : '',
              raw: parsed,
            });
          } catch (err) {
            finish({
              ok: false,
              available: true,
              statusCode: status,
              runState: '',
              updateTime: '',
              error: redactToken(`Invalid JSON from GetConversation: ${err.message}`, token),
            });
          }
        });
      },
    );

    const onAbort = () => {
      req.destroy(new Error('aborted'));
      finish({ ok: false, available: true, aborted: true, runState: '', updateTime: '', error: 'aborted' });
    };
    if (signal) {
      if (signal.aborted) {
        onAbort();
        return;
      }
      signal.addEventListener('abort', onAbort, { once: true });
    }

    req.setTimeout(Math.max(200, Number(timeoutMs) || DEFAULT_TIMEOUT_MS), () => {
      req.destroy(new Error('timeout'));
      finish({ ok: false, available: true, timedOut: true, runState: '', updateTime: '', error: 'GetConversation timed out' });
    });

    req.on('error', (err) => {
      finish({
        ok: false,
        available: true,
        runState: '',
        updateTime: '',
        error: redactToken(err?.message || 'GetConversation unreachable', token),
      });
    });

    req.write(body);
    req.end();
  });
}
