/**
 * Infrastructure Layer — Thin async RPC client for `runtime/cli.py` (SQLite WAL kernel).
 *
 * Single source of truth for all domain state reads and transactional writes.
 * Pure read calls (`decisions-snapshot`, `overview-snapshot`) NEVER mutate disk.
 * Zero external dependencies — Node.js standard library ESM only.
 */

import { execFile } from 'node:child_process';
import { existsSync, readFileSync, realpathSync } from 'node:fs';
import { createConnection } from 'node:net';
import { dirname, join, resolve as resolvePath } from 'node:path';
import { fileURLToPath } from 'node:url';
import { getDevLeadHome, isValidInstanceName, normalizeHarness } from './runtime-utils.mjs';

const MODULE_DIR = dirname(fileURLToPath(import.meta.url));
const DEFAULT_KERNEL_TIMEOUT_MS = 10_000;
const MAX_KERNEL_BUFFER_BYTES = 8 * 1024 * 1024;

function safeRealpath(targetPath) {
  try {
    return typeof realpathSync.native === 'function' ? realpathSync.native(targetPath) : realpathSync(targetPath);
  } catch {
    return resolvePath(targetPath);
  }
}

function readMetaRepoDir(devLeadHome) {
  const metaPath = devLeadHome ? join(devLeadHome, '.install-meta.json') : '';
  if (!metaPath || !existsSync(metaPath)) return '';
  try {
    const parsed = JSON.parse(readFileSync(metaPath, 'utf-8'));
    return typeof parsed?.repoDir === 'string' ? parsed.repoDir.trim() : '';
  } catch {
    return '';
  }
}

export function resolveCoreCliPath({ coreCliPath = '', devLeadHome = '', env = process.env } = {}) {
  const metaRepo = readMetaRepoDir(devLeadHome);
  const candidates = [
    String(coreCliPath || '').trim(),
    String(env?.DEV_LEAD_CORE_CLI || '').trim(),
    resolvePath(MODULE_DIR, '../../../../../..', 'runtime', 'cli.py'),
    resolvePath(MODULE_DIR, '../../../../../..', 'core', 'cli.py'),
    metaRepo ? join(metaRepo, 'runtime', 'cli.py') : '',
    metaRepo ? join(metaRepo, 'core', 'cli.py') : '',
    env?.DEV_LEAD_REPO_DIR ? join(String(env.DEV_LEAD_REPO_DIR).trim(), 'runtime', 'cli.py') : '',
    env?.DEV_LEAD_REPO_DIR ? join(String(env.DEV_LEAD_REPO_DIR).trim(), 'core', 'cli.py') : '',
  ].filter(Boolean);

  for (const cand of candidates) {
    if (existsSync(cand)) return safeRealpath(cand);
  }
  return candidates[0];
}

export const ERROR_CODE_TO_HTTP_STATUS = Object.freeze({
  INVALID_ARGS: 400,
  EVIDENCE_MISSING: 400,
  SYNC_ENVELOPE_ERROR: 400,
  SYNC_INTEGRITY_ERROR: 400,
  SYNC_VERSION_UNSUPPORTED: 400,
  FORBIDDEN: 403,
  POLICY_DENIED: 403,
  UNTRUSTED_PLUGIN: 403,
  PLUGIN_UNAVAILABLE: 403,
  OWNER_CHANGED: 403,
  NOT_FOUND: 404,
  DECISION_CONFLICT: 409,
  DECISION_REQUIRED: 409,
  STATE_CONFLICT: 409,
  INVALID_STATE_TRANSITION: 409,
  DUPLICATE: 409,
  LEASE_EXPIRED: 409,
  LEASE_CONFLICT: 409,
  DATA_DOWNGRADE: 409,
  TIMEOUT: 504,
  ETIMEDOUT: 504,
  KERNEL_ERROR: 500,
});

export function inferStatusCode(message, timedOut, errorCode = '') {
  if (timedOut) return 504;
  const normCode = String(errorCode || '').trim().toUpperCase();
  if (normCode && Object.prototype.hasOwnProperty.call(ERROR_CODE_TO_HTTP_STATUS, normCode)) {
    return ERROR_CODE_TO_HTTP_STATUS[normCode];
  }
  // Legacy fallback only when kernel did not provide a structured `errorCode`.
  const raw = String(message || '');
  const lower = raw.toLowerCase();
  if (
    lower.includes('allowedactions') ||
    lower.includes('permission') ||
    lower.includes('forbidden') ||
    lower.includes('untrusted') ||
    raw.includes('白名单') ||
    raw.includes('无权') ||
    raw.includes('未信任') ||
    raw.includes('无法执行面板动作')
  ) {
    return 403;
  }
  if (lower.includes('not found') || raw.includes('未找到')) return 404;
  if (
    lower.includes('invalid') ||
    lower.includes('must not be empty') ||
    lower.includes('missing') ||
    lower.includes('foreign key') ||
    raw.includes('不能为空') ||
    raw.includes('必须是') ||
    raw.includes('缺少必填参数')
  ) {
    return 400;
  }
  return 500;
}

function tryJson(raw) {
  if (!raw) return null;
  try { return JSON.parse(raw); } catch { return null; }
}

function pushArg(args, flag, val) {
  if (val !== undefined && val !== null && val !== '') args.push(`${flag}=${val}`);
}

export function createKernelClient({
  devLeadHome: rawHome = '',
  coreCliPath = '',
  pythonBin = '',
  timeoutMs = DEFAULT_KERNEL_TIMEOUT_MS,
  env = process.env,
} = {}) {
  const devLeadHome = getDevLeadHome(rawHome);
  const defaultPyBin = process.platform === 'win32' ? 'python' : 'python3';
  const pyBin = (pythonBin || env?.DEV_LEAD_PYTHON || defaultPyBin).trim() || defaultPyBin;
  const sockPath = String(env?.DEV_LEAD_SOCKET || '').trim() || join(devLeadHome, 'dev-lead.sock');

  function execKernelViaUds(subArgs, { timeout = timeoutMs } = {}) {
    if (process.platform === 'win32' || String(env?.DEV_LEAD_DISABLE_UDS || '').trim() === '1' || !existsSync(sockPath)) {
      return Promise.resolve({ fallback: true });
    }
    return new Promise((resolve, reject) => {
      let settled = false;
      let buf = '';
      const sock = createConnection(sockPath);
      const timer = setTimeout(() => {
        if (settled) return;
        settled = true;
        sock.destroy();
        reject(Object.assign(new Error(`Kernel UDS RPC timed out after ${timeout}ms`), { code: 'ETIMEDOUT', errorCode: 'ETIMEDOUT', statusCode: 504 }));
      }, timeout);
      if (typeof timer.unref === 'function') timer.unref();

      const done = (fn, val) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        sock.destroy();
        fn(val);
      };

      sock.once('connect', () => {
        const req = `${JSON.stringify({ op: 'cli', home: devLeadHome, args: subArgs })}\n`;
        sock.write(req);
      });
      sock.setEncoding('utf-8');
      sock.on('data', (chunk) => {
        buf += chunk;
        const nl = buf.indexOf('\n');
        if (nl === -1) return;
        const parsed = tryJson(buf.slice(0, nl).trim());
        if (!parsed || typeof parsed !== 'object') {
          done(resolve, { fallback: true });
          return;
        }
        if (parsed.ok && parsed.result && typeof parsed.result === 'object') {
          done(resolve, { fallback: false, result: parsed.result });
          return;
        }
        const errorCode = typeof parsed.errorCode === 'string' ? parsed.errorCode.trim() : '';
        const msg = String(parsed.error || 'Kernel UDS RPC failed');
        done(
          reject,
          Object.assign(new Error(msg), {
            code: errorCode || 'KERNEL_ERROR',
            errorCode: errorCode || undefined,
            exitCode: 1,
            statusCode: inferStatusCode(msg, false, errorCode),
          }),
        );
      });
      sock.once('error', () => done(resolve, { fallback: true }));
      sock.once('end', () => {
        if (!settled) done(resolve, { fallback: true });
      });
    });
  }

  function execKernelSpawn(subArgs, { timeout = timeoutMs } = {}) {
    return new Promise((resolve, reject) => {
      const cliPath = resolveCoreCliPath({ coreCliPath, devLeadHome, env });
      if (!existsSync(cliPath)) {
        reject(Object.assign(new Error(`core/cli.py not found at ${cliPath}`), { code: 'KERNEL_CLI_NOT_FOUND', statusCode: 500 }));
        return;
      }
      execFile(
        pyBin,
        [cliPath, `--home=${devLeadHome}`, ...subArgs],
        {
          encoding: 'utf-8',
          env: { ...env, DEV_LEAD_HOME: devLeadHome, PYTHONUTF8: '1', PYTHONIOENCODING: 'utf-8' },
          timeout,
          maxBuffer: MAX_KERNEL_BUFFER_BYTES,
          windowsHide: true,
        },
        (err, stdout, stderr) => {
          const outText = (stdout || '').trim();
          const errText = (stderr || '').trim();
          const parsedOut = tryJson(outText);
          const parsedErr = tryJson(errText);
          if (err) {
            const timedOut = Boolean(err.killed && err.signal);
            const errorCode = timedOut
              ? 'ETIMEDOUT'
              : (parsedErr && typeof parsedErr.errorCode === 'string' && parsedErr.errorCode.trim()) || '';
            const msg = timedOut
              ? `Kernel RPC timed out after ${timeout}ms`
              : (parsedErr && parsedErr.error) || errText || err.message || 'Kernel RPC failed';
            reject(
              Object.assign(new Error(String(msg)), {
                code: errorCode || (timedOut ? 'ETIMEDOUT' : typeof err.code === 'string' ? err.code : 'KERNEL_ERROR'),
                errorCode: errorCode || undefined,
                exitCode: typeof err.code === 'number' ? err.code : 1,
                statusCode: inferStatusCode(msg, timedOut, errorCode),
                stdout: outText,
                stderr: errText,
              }),
            );
            return;
          }
          if (!parsedOut || typeof parsedOut !== 'object') {
            reject(Object.assign(new Error('Kernel RPC returned malformed JSON'), { code: 'KERNEL_BAD_JSON', statusCode: 500, stdout: outText, stderr: errText }));
            return;
          }
          resolve(parsedOut);
        },
      );
    });
  }

  async function execKernel(subArgs, opts = {}) {
    const uds = await execKernelViaUds(subArgs, opts);
    if (!uds.fallback) return uds.result;
    return execKernelSpawn(subArgs, opts);
  }

  function getDecisionsSnapshot({ conversationId, scope, lead, includeSnoozed, includeInFlight, panelUrl, nowMs } = {}) {
    const args = ['decisions-snapshot'];
    pushArg(args, '--conversation-id', conversationId);
    pushArg(args, '--scope', scope);
    pushArg(args, '--lead', lead);
    pushArg(args, '--panel-url', panelUrl);
    if (includeSnoozed) args.push('--include-snoozed');
    if (includeInFlight) args.push('--include-in-flight');
    if (typeof nowMs === 'number' && Number.isFinite(nowMs)) pushArg(args, '--now-ms', Math.round(nowMs));
    return execKernel(args);
  }

  function getOverviewSnapshot({ conversationId, scope, lead, nowMs } = {}) {
    const args = ['overview-snapshot'];
    pushArg(args, '--conversation-id', conversationId);
    pushArg(args, '--scope', scope);
    pushArg(args, '--lead', lead);
    if (typeof nowMs === 'number' && Number.isFinite(nowMs)) pushArg(args, '--now-ms', Math.round(nowMs));
    return execKernel(args);
  }

  function listInstances() {
    return execKernel(['instance', 'list']);
  }

  async function getOwner(leadName) {
    if (!isValidInstanceName(leadName)) return null;
    const res = await execKernel(['instance', 'get-owner', `--name=${leadName}`]);
    if (!res?.ok || !res.owner) return null;
    return {
      leadName: res.owner.lead_name || leadName,
      conversationId: String(res.owner.owner_session || '').trim(),
      harness: normalizeHarness(res.owner.owner_harness, 'antigravity'),
      cwd: String(res.owner.owner_cwd || '').trim(),
      updatedAtMs: Number(res.owner.owner_updated_at_ms || 0),
    };
  }

  function submitDecision({
    lead, decisionId, key, title, option, note, message, delivery, owner, harness,
    requestId, expectedVersion, undoWindowMs, enqueueInbox, resolve,
  } = {}) {
    const args = ['decision-submit'];
    pushArg(args, '--lead', lead);
    pushArg(args, '--decision-id', decisionId);
    pushArg(args, '--key', key);
    pushArg(args, '--title', title);
    pushArg(args, '--option', option);
    pushArg(args, '--note', note);
    pushArg(args, '--message', message);
    pushArg(args, '--delivery', delivery);
    pushArg(args, '--owner', owner);
    pushArg(args, '--harness', harness);
    pushArg(args, '--request-id', requestId);
    if (typeof expectedVersion === 'number' && Number.isInteger(expectedVersion)) {
      pushArg(args, '--expected-version', expectedVersion);
    }
    if (typeof undoWindowMs === 'number' && Number.isFinite(undoWindowMs) && undoWindowMs >= 0) {
      pushArg(args, '--undo-window-ms', Math.round(undoWindowMs));
    }
    if (enqueueInbox) args.push('--enqueue-inbox');
    if (resolve) args.push('--resolve');
    return execKernel(args);
  }

  function undoDecision({ deliveryId, lead, decisionId, key, reason } = {}) {
    const args = ['decision-undo'];
    pushArg(args, '--delivery-id', deliveryId);
    pushArg(args, '--lead', lead);
    pushArg(args, '--decision-id', decisionId);
    pushArg(args, '--key', key);
    pushArg(args, '--reason', reason);
    return execKernel(args);
  }

  const enqueueInbox = (opts = {}) => submitDecision({ delivery: 'inbox_queued', ...opts, enqueueInbox: true });

  function snoozeDecision({ lead, decisionId, key, duration, untilMs, unsnooze, all } = {}) {
    const args = ['decision-snooze'];
    pushArg(args, '--lead', lead);
    pushArg(args, '--decision-id', decisionId);
    pushArg(args, '--key', key);
    pushArg(args, '--duration', duration);
    if (typeof untilMs === 'number' && Number.isFinite(untilMs)) pushArg(args, '--until-ms', Math.round(untilMs));
    if (unsnooze) args.push('--unsnooze');
    if (all) args.push('--all');
    return execKernel(args);
  }

  function clearPendingAck({ lead, decisionId, key, all } = {}) {
    const args = ['pending-ack-clear'];
    pushArg(args, '--lead', lead);
    pushArg(args, '--decision-id', decisionId);
    pushArg(args, '--key', key);
    if (all) args.push('--all');
    return execKernel(args);
  }

  function appendEvent({ lead = '', type = '', payload = {}, tsMs = null } = {}) {
    const args = ['events', 'append', `--lead=${lead}`, `--type=${type}`, `--payload-json=${JSON.stringify(payload || {})}`];
    if (typeof tsMs === 'number' && Number.isFinite(tsMs)) pushArg(args, '--ts-ms', Math.round(tsMs));
    return execKernel(args);
  }

  function listEvents({ lead = '', limit = 20 } = {}) {
    const args = ['events', 'list', `--limit=${Math.max(1, Number(limit) || 20)}`];
    pushArg(args, '--lead', lead);
    return execKernel(args);
  }

  const drainInbox = (lead) => execKernel(['inbox-drain', `--lead=${lead}`]);

  function listPlugins({ status = '', layer = '' } = {}) {
    const args = ['plugin', 'list'];
    pushArg(args, '--status', status);
    pushArg(args, '--layer', layer);
    return execKernel(args);
  }

  function runPluginAction(pluginId, actionId, payload = {}) {
    const args = ['plugin', 'action', `--id=${pluginId}`, `--action=${actionId}`];
    if (payload && typeof payload === 'object' && Object.keys(payload).length > 0) {
      args.push(`--payload=${JSON.stringify(payload)}`);
    }
    return execKernel(args, { timeout: 20_000 });
  }

  return {
    devLeadHome,
    execKernel,
    getDecisionsSnapshot,
    getOverviewSnapshot,
    listInstances,
    getOwner,
    submitDecision,
    undoDecision,
    enqueueInbox,
    snoozeDecision,
    clearPendingAck,
    appendEvent,
    listEvents,
    drainInbox,
    listPlugins,
    runPluginAction,
  };
}
