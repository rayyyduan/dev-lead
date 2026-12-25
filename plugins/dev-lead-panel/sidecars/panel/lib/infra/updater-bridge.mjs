/**
 * Infrastructure Layer — Thin Updater Bridge over `update.sh --json`.
 *
 * Delegates git checks, guardrails, fast-forward pulls, and plugin syncs to `update.sh`.
 * Strictly forbids self-exit in standalone mode (`dev-lead-panel.sh`); graceful restart
 * runs ONLY when supervised (Antigravity Sidecar `restart_policy: always`).
 */

import { execFile } from 'node:child_process';
import { existsSync, readFileSync, realpathSync } from 'node:fs';
import { dirname, join, resolve as resolvePath } from 'node:path';
import { fileURLToPath } from 'node:url';
import { atomicWriteText } from './runtime-utils.mjs';

export const DEFAULT_CHECK_THROTTLE_MS = 12 * 3600 * 1000;
export const DEFAULT_RESTART_DELAY_MS = 400;

const CHECK_TIMEOUT_MS = 20_000;
const APPLY_TIMEOUT_MS = 90_000;
const VALID_MODES = new Set(['notify', 'auto', 'off']);
const SAFE_REMOTE_RE = /^[A-Za-z0-9._-]+$/;
const AUTO_UPDATE_LINE_RE =
  /^\s*(?:[-*]\s*)?(?:\*\*)?(?:自动更新|auto[_-]?update)(?:\*\*)?\s*[:：]\s*`?([A-Za-z0-9_-]+)`?/gim;
const MODULE_DIR = dirname(fileURLToPath(import.meta.url));
const inFlightApplies = new Set();

function readJsonObj(filePath) {
  if (!filePath || !existsSync(filePath)) return null;
  try {
    const parsed = JSON.parse(readFileSync(filePath, 'utf-8').trim());
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

function safeRealpath(p) {
  try { return typeof realpathSync.native === 'function' ? realpathSync.native(p) : realpathSync(p); } catch { return resolvePath(p); }
}

export function isSupervisedMode(env = process.env) {
  if (!env || typeof env !== 'object') return false;
  const explicit = String(env.DEV_LEAD_SUPERVISED || '').trim().toLowerCase();
  if (explicit === '0' || explicit === 'false') return false;
  if (explicit === '1' || explicit === 'true') return true;
  return Boolean(
    String(env.ANTIGRAVITY_LS_ADDRESS || '').trim() ||
      String(env.ANTIGRAVITY_AGENTAPI_EXE || '').trim() ||
      String(env.ANTIGRAVITY_SIDECAR_APP_DATA_DIR || '').trim() ||
      String(env.ANTIGRAVITY_EXECUTABLE_DATA_DIR || '').trim(),
  );
}

export function createEmptyUpdateState() {
  return {
    lastCheckedAtMs: 0, available: false, remoteCommit: '', remoteVersion: '',
    localCommit: '', localVersion: '', installedVersion: '', installedCommit: '',
    driftDetected: false, behindCount: 0, aheadCount: 0, canFastForward: false,
    isClean: null, branch: '', status: 'unknown', error: '',
  };
}

function readAutoUpdateModeFromFile(filePath) {
  if (!filePath || !existsSync(filePath)) return '';
  try {
    const text = readFileSync(filePath, 'utf-8');
    AUTO_UPDATE_LINE_RE.lastIndex = 0;
    let match;
    while ((match = AUTO_UPDATE_LINE_RE.exec(text)) !== null) {
      const cand = (match[1] || '').trim().toLowerCase();
      if (VALID_MODES.has(cand)) return cand;
    }
  } catch {
    // Ignore unreadable rule file.
  }
  return '';
}

export function resolveAutoUpdateMode(devLeadHome, env = process.env) {
  const envVal = (env?.DEV_LEAD_AUTO_UPDATE || '').trim().toLowerCase();
  if (VALID_MODES.has(envVal)) return envVal;
  if (devLeadHome) {
    const localMode = readAutoUpdateModeFromFile(join(devLeadHome, 'local.md'));
    if (localMode) return localMode;
    const prefsMode = readAutoUpdateModeFromFile(join(devLeadHome, 'preferences.md'));
    if (prefsMode) return prefsMode;
  }
  return 'notify';
}

export function readInstallMeta(devLeadHome) {
  const parsed = devLeadHome ? readJsonObj(join(devLeadHome, '.install-meta.json')) : null;
  if (!parsed) return null;
  return {
    repoDir: typeof parsed.repoDir === 'string' ? parsed.repoDir.trim() : '',
    configDir: typeof parsed.configDir === 'string' ? parsed.configDir.trim() : '',
    skillDst: typeof parsed.skillDst === 'string' ? parsed.skillDst.trim() : '',
    linkAllClients: Boolean(parsed.linkAllClients),
    linkPlugin: Boolean(parsed.linkPlugin),
    harnesses: Array.isArray(parsed.harnesses) ? parsed.harnesses : [],
    installedVersion: typeof parsed.installedVersion === 'string' ? parsed.installedVersion.trim() : '',
    installedCommit: typeof parsed.installedCommit === 'string' ? parsed.installedCommit.trim() : '',
    installedAt: typeof parsed.installedAt === 'string' ? parsed.installedAt.trim() : '',
  };
}

export function loadUpdateState(devLeadHome) {
  const empty = createEmptyUpdateState();
  const parsed = devLeadHome ? readJsonObj(join(devLeadHome, '.update-check.json')) : null;
  return parsed ? { ...empty, ...parsed } : empty;
}

export function saveUpdateState(devLeadHome, patch) {
  const next = { ...createEmptyUpdateState(), ...(patch || {}) };
  if (devLeadHome) atomicWriteText(join(devLeadHome, '.update-check.json'), `${JSON.stringify(next, null, 2)}\n`, 0o600);
  return next;
}

export function resolveUpdateScriptPath(devLeadHome, { updateScriptPath = '', env = process.env } = {}) {
  const meta = readInstallMeta(devLeadHome);
  const candidates = [
    String(updateScriptPath || '').trim(),
    String(env?.DEV_LEAD_UPDATE_SCRIPT || '').trim(),
    meta?.repoDir ? join(meta.repoDir, 'update.sh') : '',
    resolvePath(MODULE_DIR, '../../../../../..', 'update.sh'),
  ].filter(Boolean);
  for (const cand of candidates) {
    if (existsSync(cand)) return safeRealpath(cand);
  }
  return '';
}

function execUpdateScript(scriptPath, args, { devLeadHome, timeoutMs, env = process.env }) {
  return new Promise((resolve) => {
    execFile(
      'bash',
      [scriptPath, ...args],
      { encoding: 'utf-8', env: { ...env, DEV_LEAD_HOME: devLeadHome, GIT_TERMINAL_PROMPT: '0' }, timeout: timeoutMs, maxBuffer: 4 * 1024 * 1024 },
      (err, stdout, stderr) => {
        const out = (stdout || '').trim();
        if (out) {
          try {
            const parsed = JSON.parse(out);
            if (parsed && typeof parsed === 'object') { resolve(parsed); return; }
          } catch {
            // Fall through to error state.
          }
        }
        resolve({
          ...createEmptyUpdateState(),
          ok: false,
          status: 'error',
          restartRecommended: false,
          error: (stderr || '').trim() || err?.message || 'update.sh execution failed',
        });
      },
    );
  });
}

export async function checkForUpdates(
  devLeadHome,
  { force = false, throttleMs = DEFAULT_CHECK_THROTTLE_MS, nowMs = Date.now(), remote = 'origin', updateScriptPath = '', env = process.env } = {},
) {
  const mode = resolveAutoUpdateMode(devLeadHome, env);
  if (mode === 'off') return { ...createEmptyUpdateState(), mode: 'off', skipped: true, cached: false, status: 'off' };

  const meta = readInstallMeta(devLeadHome);
  if (!meta || !meta.repoDir) return { ...createEmptyUpdateState(), mode, skipped: true, cached: false, status: 'skipped_no_meta' };
  if (!existsSync(meta.repoDir)) {
    return {
      ...createEmptyUpdateState(), mode, skipped: true, cached: false,
      installedVersion: meta.installedVersion, installedCommit: meta.installedCommit,
      status: 'skipped_not_git', error: 'Repository directory not found',
    };
  }

  const cached = loadUpdateState(devLeadHome);
  if (!force && cached.lastCheckedAtMs > 0 && nowMs - cached.lastCheckedAtMs < throttleMs) {
    return { ...cached, mode, cached: true, skipped: false };
  }

  const scriptPath = resolveUpdateScriptPath(devLeadHome, { updateScriptPath, env });
  if (!scriptPath) return { ...createEmptyUpdateState(), mode, cached: false, skipped: true, status: 'error', error: 'update.sh not found' };

  const safeRemote = SAFE_REMOTE_RE.test(String(remote || '')) ? String(remote) : 'origin';
  const raw = await execUpdateScript(scriptPath, ['--check', '--json', '--remote', safeRemote], { devLeadHome, timeoutMs: CHECK_TIMEOUT_MS, env });
  const saved = saveUpdateState(devLeadHome, { ...raw, lastCheckedAtMs: nowMs });
  return { ...saved, mode, cached: false, skipped: false };
}

export async function applyUpdate(
  devLeadHome,
  { forceSync = false, remote = 'origin', restartDelayMs = DEFAULT_RESTART_DELAY_MS, onBeforeRestart = null, supervised, updateScriptPath = '', env = process.env } = {},
) {
  const lockKey = safeRealpath(devLeadHome || '.');
  if (inFlightApplies.has(lockKey)) {
    return { ok: false, status: 'in_progress', restartRecommended: false, restarting: false, error: 'Update already running' };
  }
  const meta = readInstallMeta(devLeadHome);
  if (!meta || !meta.repoDir) return { ok: false, status: 'skipped_no_meta', restartRecommended: false, restarting: false, error: 'Missing .install-meta.json' };
  if (!existsSync(meta.repoDir)) return { ok: false, status: 'skipped_not_git', restartRecommended: false, restarting: false, error: 'Repository directory not found' };

  const scriptPath = resolveUpdateScriptPath(devLeadHome, { updateScriptPath, env });
  if (!scriptPath) return { ok: false, status: 'error', restartRecommended: false, restarting: false, error: 'update.sh not found' };

  const safeRemote = SAFE_REMOTE_RE.test(String(remote || '')) ? String(remote) : 'origin';
  const args = ['--json', '--remote', safeRemote, ...(forceSync ? ['--force-sync'] : [])];

  inFlightApplies.add(lockKey);
  try {
    const raw = await execUpdateScript(scriptPath, args, { devLeadHome, timeoutMs: APPLY_TIMEOUT_MS, env });
    const isManaged = typeof supervised === 'boolean' ? supervised : isSupervisedMode(env);
    const shouldRestart = Boolean(raw.ok && raw.restartRecommended && isManaged);
    const manualRestartRequired = Boolean(raw.ok && raw.restartRecommended && !isManaged);
    if (raw.ok) saveUpdateState(devLeadHome, { ...raw, available: false, driftDetected: false, lastCheckedAtMs: Date.now() });

    const result = { ...raw, supervised: isManaged, restarting: shouldRestart, manualRestartRequired };
    if (shouldRestart && typeof onBeforeRestart === 'function') {
      const delay = Number.isFinite(restartDelayMs) && restartDelayMs >= 0 ? restartDelayMs : DEFAULT_RESTART_DELAY_MS;
      setTimeout(() => { try { onBeforeRestart(result); } catch { /* isolate */ } }, delay);
    }
    return result;
  } finally {
    inFlightApplies.delete(lockKey);
  }
}

export function createAutoUpdateScheduler({
  devLeadHome, hasActiveUndoOrBusy = () => false, onUpdateReady = null, onRequestRestart = null,
  intervalMs = DEFAULT_CHECK_THROTTLE_MS, initialDelayMs = 15_000, busyRetryMs = 5_000,
  restartDelayMs = DEFAULT_RESTART_DELAY_MS, remote = 'origin', throttleMs = null,
  supervised, autoStart = true, env = process.env,
} = {}) {
  let stopped = false;
  let running = false;
  let initialTimer = null;
  let intervalTimer = null;
  let busyRetryTimer = null;
  let lastStatus = null;

  const effInterval = Number.isFinite(intervalMs) && intervalMs > 0 ? intervalMs : DEFAULT_CHECK_THROTTLE_MS;
  const effThrottle =
    typeof throttleMs === 'number' && Number.isFinite(throttleMs) && throttleMs >= 0
      ? throttleMs
      : Math.max(0, Math.min(DEFAULT_CHECK_THROTTLE_MS, effInterval - 1000));
  const isBusy = () => { try { return Boolean(hasActiveUndoOrBusy?.()); } catch { return false; } };
  const safeCall = (fn, arg) => { if (typeof fn === 'function') { try { Promise.resolve(fn(arg)).catch(() => {}); } catch { /* isolate */ } } };

  async function runTick({ force = false } = {}) {
    if (stopped || running) return lastStatus;
    running = true;
    try {
      const st = await checkForUpdates(devLeadHome, { force, throttleMs: effThrottle, remote, env });
      lastStatus = st;
      if (stopped || st.skipped || st.mode === 'off') return st;

      if (st.mode === 'auto' && st.isClean === true && (st.driftDetected || (st.behindCount > 0 && st.canFastForward))) {
        if (isBusy()) {
          lastStatus = { ...st, deferredBusy: true };
          safeCall(onUpdateReady, lastStatus);
          if (!busyRetryTimer) {
            busyRetryTimer = setTimeout(() => { busyRetryTimer = null; runTick({ force: false }).catch(() => {}); }, Math.max(50, busyRetryMs));
            busyRetryTimer.unref?.();
          }
          return lastStatus;
        }
        const res = await applyUpdate(devLeadHome, {
          remote, restartDelayMs, supervised, env,
          onBeforeRestart: (r) => { if (!stopped) safeCall(onRequestRestart, r); },
        });
        lastStatus = res;
        if (res.manualRestartRequired) safeCall(onUpdateReady, res);
        return res;
      }
      if (st.available) safeCall(onUpdateReady, st);
      return st;
    } catch {
      return lastStatus;
    } finally {
      running = false;
    }
  }

  function start() {
    if (stopped) return;
    if (!intervalTimer) { intervalTimer = setInterval(() => runTick({ force: false }).catch(() => {}), effInterval); intervalTimer.unref?.(); }
    if (!initialTimer && Number.isFinite(initialDelayMs) && initialDelayMs >= 0) {
      initialTimer = setTimeout(() => { initialTimer = null; runTick({ force: false }).catch(() => {}); }, initialDelayMs);
      initialTimer.unref?.();
    }
  }

  function stop() {
    stopped = true;
    if (initialTimer) clearTimeout(initialTimer);
    if (busyRetryTimer) clearTimeout(busyRetryTimer);
    if (intervalTimer) clearInterval(intervalTimer);
    initialTimer = busyRetryTimer = intervalTimer = null;
  }

  if (autoStart) start();
  return { start, stop, close: stop, checkNow: ({ force = true } = {}) => runTick({ force }), getLastStatus: () => lastStatus, isRunning: () => running };
}
