/**
 * HTTP Layer — Ultra-thin plugin proxy handlers (`GET /api/plugins` & `POST /api/plugins/:id/action`).
 *
 * Strictly delegates all plugin listing, allowlist validation (`allowedActions`),
 * execution, and `.rev` bumping to the Layer 1 Python kernel (`core/cli.py`).
 * Zero external dependencies — Node.js standard library ESM only.
 */

import { readJsonBody, sendJson } from './security.mjs';

const PLUGIN_ID_RE = /^[a-z][a-z0-9-]{1,23}\.[a-z0-9][a-z0-9-]{1,47}$/;
const ACTION_ID_RE = /^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$/;

export function isValidPluginId(id) {
  return typeof id === 'string' && PLUGIN_ID_RE.test(id.trim());
}

export function isValidPluginActionId(action) {
  return typeof action === 'string' && ACTION_ID_RE.test(action.trim());
}

export function createPluginHandlers({ kernelClient, broadcastStateChanged }) {
  async function handleGetPlugins(_req, res, url) {
    const status = (url.searchParams.get('status') || '').trim();
    const layer = (url.searchParams.get('layer') || '').trim();
    const result = await kernelClient.listPlugins({ status, layer });
    sendJson(res, 200, result);
  }

  async function handlePluginAction(req, res, rawPluginId) {
    const pluginId = String(rawPluginId || '').trim();
    if (!isValidPluginId(pluginId)) {
      sendJson(res, 400, { ok: false, error: '非法插件 ID 格式' });
      return;
    }

    const body = await readJsonBody(req);
    const actionId = String(body.action || body.actionId || '').trim();
    if (!isValidPluginActionId(actionId)) {
      sendJson(res, 400, { ok: false, error: '缺少或非法的 action 参数' });
      return;
    }

    const payload = body.payload === undefined ? {} : body.payload;
    if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
      sendJson(res, 400, { ok: false, error: 'payload 必须是 JSON 对象' });
      return;
    }

    try {
      const result = await kernelClient.runPluginAction(pluginId, actionId, payload);
      broadcastStateChanged?.('plugin_action');
      sendJson(res, 200, result);
    } catch (err) {
      const status = err.statusCode && Number.isInteger(err.statusCode) ? err.statusCode : 500;
      sendJson(res, status, {
        ok: false,
        pluginId,
        action: actionId,
        error: err.message || '插件动作执行失败',
      });
    }
  }

  return { handleGetPlugins, handlePluginAction };
}
