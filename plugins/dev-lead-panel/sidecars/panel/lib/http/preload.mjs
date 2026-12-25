/**
 * HTTP Layer — Antigravity Sidecar preload.js loader + standalone browser shim.
 */

import { existsSync, readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { getAppDataDirs } from '../infra/runtime-utils.mjs';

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
    return fetch(url, { credentials: 'same-origin', ...options, headers });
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

export function loadPreloadJs() {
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
