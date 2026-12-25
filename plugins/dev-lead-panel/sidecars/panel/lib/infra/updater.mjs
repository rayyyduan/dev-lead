/**
 * Infrastructure Layer — Zero-dependency auto-update engine core for dev-lead.
 *
 * Manages:
 *  - Auto-update policy resolution (`DEV_LEAD_AUTO_UPDATE` / `preferences.md`)
 *  - Installation metadata reading (`.install-meta.json`)
 *  - Persistent throttled check cache (`.update-check.json`)
 *  - Safe async git checks & fast-forward-only updates + local plugin drift healing
 *  - Background unref()'d update scheduler for `notify` and `auto` modes
 */

import { execFile } from 'node:child_process';
import { existsSync, readFileSync, realpathSync } from 'node:fs';
import { dirname, join, resolve as resolvePath } from 'node:path';
import { fileURLToPath } from 'node:url';
import { atomicWriteText } from './fs-store.mjs';

export const DEFAULT_CHECK_THROTTLE_MS = 12 * 3600 * 1000;
export const DEFAULT_GIT_TIMEOUT_MS = 8_000;
export const DEFAULT_APPLY_TIMEOUT_MS = 15_000;
export const DEFAULT_INSTALL_TIMEOUT_MS = 60_000;
export const DEFAULT_RESTART_DELAY_MS = 400;

const VALID_MODES = new Set(['notify', 'auto', 'off']);
const SAFE_REMOTE_RE = /^[A-Za-z0-9._-]+$/;
const AUTO_UPDATE_LINE_RE =
  /^\s*(?:[-*]\s*)?(?:\*\*)?(?:自动更新|auto[_-]?update)(?:\*\*)?\s*[:：]\s*`?([A-Za-z0-9_-]+)`?/gim;

const MODULE_DIR = dirname(fileURLToPath(import.meta.url));
const inFlightApplies = new Set();

function safeRealpath(targetPath) {
  try {
    return realpathSync(targetPath);
  } catch {
    return resolvePath(targetPath);
  }
}

function readJsonObject(filePath) {
  if (!filePath || !existsSync(filePath)) return null;
  try {
    const raw = readFileSync(filePath, 'utf-8').trim();
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return null;
    return parsed;
  } catch {
    return null;
  }
}

function readPluginVersion(pluginDir) {
  const data = readJsonObject(join(pluginDir, 'plugin.json'));
  return typeof data?.version === 'string' ? data.version.trim() : '';
}

function getAllowedBranches(env = process.env) {
  const override = (env?.DEV_LEAD_UPDATE_BRANCH || '').trim();
  return override ? [override] : ['main', 'master'];
}

function resolveFallbackRepoDir() {
  // plugins/dev-lead-panel/sidecars/panel/lib/infra -> repo root (6 levels up)
  const candidate = resolvePath(MODULE_DIR, '../../../../../..');
  if (
    existsSync(join(candidate, 'install.sh')) &&
    existsSync(join(candidate, 'plugins', 'dev-lead-panel', 'plugin.json'))
  ) {
    return safeRealpath(candidate);
  }
  return '';
}

function resolveRepoDir(meta, overrideRepoDir = '') {
  const explicit = (overrideRepoDir || '').trim();
  if (explicit && existsSync(explicit)) {
    return safeRealpath(explicit);
  }
  if (meta?.repoDir && existsSync(meta.repoDir)) {
    return safeRealpath(meta.repoDir);
  }
  return resolveFallbackRepoDir();
}

function computeDriftDetected({ meta, localCommit, localVersion }) {
  if (!meta || meta.linkPlugin) return false;
  const installedCommit = meta.installedCommit || '';
  const installedVersion = meta.installedVersion || '';
  let installedPluginVersion = '';
  if (meta.configDir) {
    installedPluginVersion = readPluginVersion(join(meta.configDir, 'plugins', 'dev-lead-panel'));
  }
  return Boolean(
    (installedCommit && localCommit && localCommit !== installedCommit) ||
      (installedVersion && localVersion && localVersion !== installedVersion) ||
      (installedPluginVersion && localVersion && localVersion !== installedPluginVersion),
  );
}

function execGit(repoDir, args, { timeoutMs = DEFAULT_GIT_TIMEOUT_MS } = {}) {
  return new Promise((resolve) => {
    const env = { ...process.env, GIT_TERMINAL_PROMPT: '0' };
    execFile(
      'git',
      ['-C', repoDir, ...args],
      { encoding: 'utf-8', env, timeout: timeoutMs, maxBuffer: 2 * 1024 * 1024 },
      (err, stdout, stderr) => {
        const out = (stdout || '').trim();
        const errText = (stderr || '').trim();
        if (err) {
          const timedOut = Boolean(err.killed && err.signal);
          const msg = timedOut
            ? `git ${args[0] || ''} timed out after ${timeoutMs}ms`
            : errText || err.message || 'git command failed';
          resolve({
            ok: false,
            code: typeof err.code === 'number' ? err.code : 1,
            stdout: out,
            stderr: errText,
            error: msg,
            timedOut,
          });
          return;
        }
        resolve({ ok: true, code: 0, stdout: out, stderr: errText, error: '', timedOut: false });
      },
    );
  });
}

function execInstallScript(repoDir, devLeadHome, meta, { timeoutMs = DEFAULT_INSTALL_TIMEOUT_MS } = {}) {
  return new Promise((resolve) => {
    const installScript = join(repoDir, 'install.sh');
    if (!existsSync(installScript)) {
      resolve({ ok: false, error: `install.sh not found in ${repoDir}`, output: '' });
      return;
    }

    const linkAll = Boolean(meta?.linkAllClients);
    const linkPlugin = Boolean(meta?.linkPlugin);
    const args = [installScript];
    if (linkAll) args.push('--all-clients');
    if (linkPlugin) args.push('--link-plugin');

    const env = {
      ...process.env,
      DEV_LEAD_HOME: devLeadHome,
      DEV_LEAD_LINK_ALL_CLIENTS: linkAll ? '1' : '0',
      DEV_LEAD_LINK_PLUGIN: linkPlugin ? '1' : '0',
    };

    if (meta?.configDir) {
      env.ANTIGRAVITY_CONFIG_DIR = meta.configDir;
    }

    if (meta?.skillDst) {
      const suffix = '/.agents/skills/dev-lead';
      if (meta.skillDst.endsWith(suffix)) {
        const derivedHome = meta.skillDst.slice(0, -suffix.length);
        if (derivedHome && existsSync(derivedHome)) {
          env.HOME = derivedHome;
          delete env.DEV_LEAD_SKILL_DIR;
        } else {
          env.DEV_LEAD_SKILL_DIR = meta.skillDst;
        }
      } else {
        env.DEV_LEAD_SKILL_DIR = meta.skillDst;
      }
    }

    execFile(
      'bash',
      args,
      { cwd: repoDir, env, encoding: 'utf-8', timeout: timeoutMs, maxBuffer: 2 * 1024 * 1024 },
      (err, stdout, stderr) => {
        const output = `${stdout || ''}\n${stderr || ''}`.trim();
        if (err) {
          resolve({
            ok: false,
            error: output || err.message || 'install.sh failed',
            output,
          });
          return;
        }
        resolve({ ok: true, error: '', output });
      },
    );
  });
}

// ---------- Policy & Persistence ----------

export function createEmptyUpdateState() {
  return {
    lastCheckedAtMs: 0,
    available: false,
    remoteCommit: '',
    remoteVersion: '',
    localCommit: '',
    localVersion: '',
    installedVersion: '',
    installedCommit: '',
    driftDetected: false,
    behindCount: 0,
    aheadCount: 0,
    canFastForward: false,
    isClean: null,
    branch: '',
    status: 'unknown',
    error: '',
  };
}

/**
 * Resolve auto-update strategy: 'notify' | 'auto' | 'off' (default 'notify').
 * Priority: DEV_LEAD_AUTO_UPDATE env var > preferences.md > 'notify'.
 */
export function resolveAutoUpdateMode(devLeadHome) {
  const envVal = (process.env.DEV_LEAD_AUTO_UPDATE || '').trim().toLowerCase();
  if (VALID_MODES.has(envVal)) {
    return envVal;
  }
  if (devLeadHome) {
    const prefsPath = join(devLeadHome, 'preferences.md');
    if (existsSync(prefsPath)) {
      try {
        const text = readFileSync(prefsPath, 'utf-8');
        AUTO_UPDATE_LINE_RE.lastIndex = 0;
        let match;
        while ((match = AUTO_UPDATE_LINE_RE.exec(text)) !== null) {
          const cand = (match[1] || '').trim().toLowerCase();
          if (VALID_MODES.has(cand)) {
            return cand;
          }
        }
      } catch {
        // Fallback to default mode on unreadable preferences.md.
      }
    }
  }
  return 'notify';
}

/**
 * Read installation metadata written by install.sh (.install-meta.json).
 */
export function readInstallMeta(devLeadHome) {
  if (!devLeadHome) return null;
  const parsed = readJsonObject(join(devLeadHome, '.install-meta.json'));
  if (!parsed) return null;
  return {
    repoDir: typeof parsed.repoDir === 'string' ? parsed.repoDir.trim() : '',
    configDir: typeof parsed.configDir === 'string' ? parsed.configDir.trim() : '',
    skillDst: typeof parsed.skillDst === 'string' ? parsed.skillDst.trim() : '',
    linkAllClients: Boolean(parsed.linkAllClients),
    linkPlugin: Boolean(parsed.linkPlugin),
    installedVersion: typeof parsed.installedVersion === 'string' ? parsed.installedVersion.trim() : '',
    installedCommit: typeof parsed.installedCommit === 'string' ? parsed.installedCommit.trim() : '',
    installedAt: typeof parsed.installedAt === 'string' ? parsed.installedAt.trim() : '',
  };
}

/**
 * Load persisted update check cache from .update-check.json.
 */
export function loadUpdateState(devLeadHome) {
  const base = createEmptyUpdateState();
  if (!devLeadHome) return base;
  const parsed = readJsonObject(join(devLeadHome, '.update-check.json'));
  if (!parsed) return base;
  return {
    ...base,
    lastCheckedAtMs: typeof parsed.lastCheckedAtMs === 'number' && Number.isFinite(parsed.lastCheckedAtMs)
      ? parsed.lastCheckedAtMs
      : 0,
    available: Boolean(parsed.available),
    remoteCommit: typeof parsed.remoteCommit === 'string' ? parsed.remoteCommit : '',
    remoteVersion: typeof parsed.remoteVersion === 'string' ? parsed.remoteVersion : '',
    localCommit: typeof parsed.localCommit === 'string' ? parsed.localCommit : '',
    localVersion: typeof parsed.localVersion === 'string' ? parsed.localVersion : '',
    installedVersion: typeof parsed.installedVersion === 'string' ? parsed.installedVersion : '',
    installedCommit: typeof parsed.installedCommit === 'string' ? parsed.installedCommit : '',
    driftDetected: Boolean(parsed.driftDetected),
    behindCount: typeof parsed.behindCount === 'number' && Number.isFinite(parsed.behindCount)
      ? parsed.behindCount
      : 0,
    aheadCount: typeof parsed.aheadCount === 'number' && Number.isFinite(parsed.aheadCount)
      ? parsed.aheadCount
      : 0,
    canFastForward: Boolean(parsed.canFastForward),
    isClean: typeof parsed.isClean === 'boolean' ? parsed.isClean : null,
    branch: typeof parsed.branch === 'string' ? parsed.branch : '',
    status: typeof parsed.status === 'string' && parsed.status ? parsed.status : 'unknown',
    error: typeof parsed.error === 'string' ? parsed.error : '',
  };
}

/**
 * Atomically persist update check cache to .update-check.json (0600).
 */
export function saveUpdateState(devLeadHome, state) {
  const normalized = {
    ...createEmptyUpdateState(),
    ...(state && typeof state === 'object' ? state : {}),
  };
  if (devLeadHome) {
    try {
      atomicWriteText(join(devLeadHome, '.update-check.json'), `${JSON.stringify(normalized, null, 2)}\n`, 0o600);
    } catch {
      // Best-effort cache persistence; never throw into callers.
    }
  }
  return normalized;
}

// ---------- Git Inspection Helper ----------

async function inspectLocalRepo(repoDir, meta, { timeoutMs = DEFAULT_GIT_TIMEOUT_MS } = {}) {
  const localVersion = repoDir ? readPluginVersion(join(repoDir, 'plugins', 'dev-lead-panel')) : '';
  const installedVersion = meta?.installedVersion || '';
  const installedCommit = meta?.installedCommit || '';

  if (!repoDir || !existsSync(repoDir)) {
    return {
      isGitRepo: false,
      repoDir: repoDir || '',
      localCommit: '',
      localVersion,
      installedVersion,
      installedCommit,
      branch: '',
      isClean: null,
      driftDetected: false,
      error: 'Repository directory not found',
    };
  }

  const top = await execGit(repoDir, ['rev-parse', '--show-toplevel'], { timeoutMs });
  const isGitRepo = Boolean(top.ok && top.stdout && safeRealpath(top.stdout) === safeRealpath(repoDir));
  if (!isGitRepo) {
    const driftDetected = computeDriftDetected({ meta, localCommit: '', localVersion });
    return {
      isGitRepo: false,
      repoDir,
      localCommit: '',
      localVersion,
      installedVersion,
      installedCommit,
      branch: '',
      isClean: null,
      driftDetected,
      error: top.error || `${repoDir} is not a git repository`,
    };
  }

  const [headRes, branchRes, statusRes] = await Promise.all([
    execGit(repoDir, ['rev-parse', 'HEAD'], { timeoutMs }),
    execGit(repoDir, ['symbolic-ref', '--short', '-q', 'HEAD'], { timeoutMs }),
    execGit(repoDir, ['status', '--porcelain'], { timeoutMs }),
  ]);

  const localCommit = headRes.ok ? headRes.stdout : '';
  const branch = branchRes.ok ? branchRes.stdout : '';
  const isClean = statusRes.ok ? statusRes.stdout.length === 0 : null;
  const driftDetected = computeDriftDetected({ meta, localCommit, localVersion });

  return {
    isGitRepo: true,
    repoDir,
    localCommit,
    localVersion,
    installedVersion,
    installedCommit,
    branch,
    isClean,
    driftDetected,
    error: '',
  };
}

async function inspectRemoteDiff(repoDir, branch, remote, { timeoutMs = DEFAULT_GIT_TIMEOUT_MS } = {}) {
  const remoteCheck = await execGit(repoDir, ['remote', 'get-url', remote], { timeoutMs });
  if (!remoteCheck.ok) {
    return {
      ok: false,
      noRemote: true,
      remoteCommit: '',
      remoteVersion: '',
      aheadCount: 0,
      behindCount: 0,
      canFastForward: false,
      diverged: false,
      error: remoteCheck.error || `Git remote '${remote}' not configured`,
    };
  }

  const fetchRes = await execGit(repoDir, ['fetch', '--quiet', remote, branch], { timeoutMs });
  if (!fetchRes.ok) {
    return {
      ok: false,
      noRemote: false,
      remoteCommit: '',
      remoteVersion: '',
      aheadCount: 0,
      behindCount: 0,
      canFastForward: false,
      diverged: false,
      error: fetchRes.error || `Failed to fetch ${remote}/${branch}`,
    };
  }

  let refRes = await execGit(repoDir, ['rev-parse', '--verify', `refs/remotes/${remote}/${branch}`], { timeoutMs });
  if (!refRes.ok || !refRes.stdout) {
    refRes = await execGit(repoDir, ['rev-parse', '--verify', 'FETCH_HEAD'], { timeoutMs });
  }
  if (!refRes.ok || !refRes.stdout) {
    return {
      ok: false,
      noRemote: true,
      remoteCommit: '',
      remoteVersion: '',
      aheadCount: 0,
      behindCount: 0,
      canFastForward: false,
      diverged: false,
      error: refRes.error || `Unable to resolve remote ref for ${remote}/${branch}`,
    };
  }

  const remoteCommit = refRes.stdout;
  const countRes = await execGit(repoDir, ['rev-list', '--left-right', '--count', `HEAD...${remoteCommit}`], {
    timeoutMs,
  });
  if (!countRes.ok) {
    return {
      ok: false,
      noRemote: false,
      remoteCommit,
      remoteVersion: '',
      aheadCount: 0,
      behindCount: 0,
      canFastForward: false,
      diverged: false,
      error: countRes.error || 'Failed to compute ahead/behind commit counts',
    };
  }

  const parts = countRes.stdout.split(/\s+/);
  const aheadCount = Number.parseInt(parts[0] || '0', 10) || 0;
  const behindCount = Number.parseInt(parts[1] || '0', 10) || 0;

  let canFastForward = false;
  let diverged = false;
  if (behindCount > 0) {
    if (aheadCount === 0) {
      const ancRes = await execGit(repoDir, ['merge-base', '--is-ancestor', 'HEAD', remoteCommit], { timeoutMs });
      if (ancRes.ok) {
        canFastForward = true;
      } else {
        diverged = true;
      }
    } else {
      diverged = true;
    }
  }

  let remoteVersion = '';
  if (behindCount > 0) {
    const showRes = await execGit(repoDir, ['show', `${remoteCommit}:plugins/dev-lead-panel/plugin.json`], {
      timeoutMs,
    });
    if (showRes.ok && showRes.stdout) {
      try {
        const parsed = JSON.parse(showRes.stdout);
        if (parsed && typeof parsed.version === 'string') {
          remoteVersion = parsed.version.trim();
        }
      } catch {
        remoteVersion = '';
      }
    }
  }

  return {
    ok: true,
    noRemote: false,
    remoteCommit,
    remoteVersion,
    aheadCount,
    behindCount,
    canFastForward,
    diverged,
    error: '',
  };
}

// ---------- Core Engine APIs ----------

/**
 * Check for remote updates and local plugin copy drift.
 * Never throws; degrades silently on offline / git errors.
 */
export async function checkForUpdates(
  devLeadHome,
  {
    force = false,
    throttleMs = DEFAULT_CHECK_THROTTLE_MS,
    remote = 'origin',
    timeoutMs = DEFAULT_GIT_TIMEOUT_MS,
    nowMs = Date.now(),
    repoDir: overrideRepoDir = '',
  } = {},
) {
  const mode = resolveAutoUpdateMode(devLeadHome);
  if (mode === 'off') {
    return {
      ...createEmptyUpdateState(),
      mode: 'off',
      skipped: true,
      cached: false,
      status: 'off',
    };
  }

  if (!force && throttleMs > 0) {
    const cached = loadUpdateState(devLeadHome);
    if (cached.lastCheckedAtMs > 0 && nowMs - cached.lastCheckedAtMs < throttleMs) {
      return {
        ...cached,
        mode,
        skipped: false,
        cached: true,
      };
    }
  }

  try {
    if (!SAFE_REMOTE_RE.test(remote || '')) {
      const state = saveUpdateState(devLeadHome, {
        lastCheckedAtMs: nowMs,
        status: 'error',
        error: `Invalid git remote name: ${remote}`,
      });
      return { ...state, mode, skipped: false, cached: false };
    }

    const meta = readInstallMeta(devLeadHome);
    const repoDir = resolveRepoDir(meta, overrideRepoDir);
    const local = await inspectLocalRepo(repoDir, meta, { timeoutMs });

    if (!local.isGitRepo) {
      const state = saveUpdateState(devLeadHome, {
        lastCheckedAtMs: nowMs,
        available: local.driftDetected,
        localCommit: '',
        localVersion: local.localVersion,
        installedVersion: local.installedVersion,
        installedCommit: local.installedCommit,
        driftDetected: local.driftDetected,
        status: local.driftDetected ? 'drift_detected' : 'skipped_not_git',
        error: local.error,
      });
      return { ...state, mode, skipped: false, cached: false };
    }

    const allowedBranches = getAllowedBranches();
    if (!local.branch || !allowedBranches.includes(local.branch)) {
      const state = saveUpdateState(devLeadHome, {
        lastCheckedAtMs: nowMs,
        available: false,
        localCommit: local.localCommit,
        localVersion: local.localVersion,
        installedVersion: local.installedVersion,
        installedCommit: local.installedCommit,
        driftDetected: local.driftDetected,
        canFastForward: false,
        isClean: local.isClean,
        branch: local.branch,
        status: 'skipped_branch',
        error: `Current branch '${local.branch || 'detached HEAD'}' is not in allowed branches (${allowedBranches.join(', ')})`,
      });
      return { ...state, mode, skipped: false, cached: false };
    }

    const diff = await inspectRemoteDiff(repoDir, local.branch, remote, { timeoutMs });
    if (!diff.ok) {
      const status = local.driftDetected && local.isClean !== false
        ? 'drift_detected'
        : diff.noRemote
          ? 'skipped_no_remote'
          : 'offline';
      const state = saveUpdateState(devLeadHome, {
        lastCheckedAtMs: nowMs,
        available: local.driftDetected,
        remoteCommit: '',
        remoteVersion: '',
        localCommit: local.localCommit,
        localVersion: local.localVersion,
        installedVersion: local.installedVersion,
        installedCommit: local.installedCommit,
        driftDetected: local.driftDetected,
        behindCount: 0,
        aheadCount: 0,
        canFastForward: false,
        isClean: local.isClean,
        branch: local.branch,
        status,
        error: diff.error,
      });
      return { ...state, mode, skipped: false, cached: false };
    }

    const available = Boolean(!diff.diverged && ((diff.behindCount > 0 && diff.canFastForward) || local.driftDetected));
    let status = 'up_to_date';
    if (diff.diverged) {
      status = 'skipped_diverged';
    } else if (local.isClean === false && available) {
      status = 'skipped_dirty';
    } else if (diff.behindCount > 0 && diff.canFastForward) {
      status = 'update_available';
    } else if (local.driftDetected) {
      status = 'drift_detected';
    }

    const state = saveUpdateState(devLeadHome, {
      lastCheckedAtMs: nowMs,
      available,
      remoteCommit: diff.remoteCommit,
      remoteVersion: diff.remoteVersion,
      localCommit: local.localCommit,
      localVersion: local.localVersion,
      installedVersion: local.installedVersion,
      installedCommit: local.installedCommit,
      driftDetected: local.driftDetected,
      behindCount: diff.behindCount,
      aheadCount: diff.aheadCount,
      canFastForward: diff.canFastForward,
      isClean: local.isClean,
      branch: local.branch,
      status,
      error: '',
    });

    return { ...state, mode, skipped: false, cached: false };
  } catch (err) {
    const state = saveUpdateState(devLeadHome, {
      lastCheckedAtMs: nowMs,
      status: 'error',
      error: err?.message || String(err),
    });
    return { ...state, mode, skipped: false, cached: false };
  }
}

function scheduleRestartCallback(onBeforeRestart, result, restartDelayMs) {
  if (typeof onBeforeRestart !== 'function' || !result?.restartRecommended) return;
  const delay = Number.isFinite(restartDelayMs) && restartDelayMs >= 0 ? restartDelayMs : DEFAULT_RESTART_DELAY_MS;
  setTimeout(() => {
    try {
      Promise.resolve(onBeforeRestart(result)).catch(() => {});
    } catch {
      // Never crash on restart callback error.
    }
  }, delay);
}

/**
 * Safely apply a fast-forward update (or sync local plugin drift) with the
 * exact same guardrails as update.sh:
 *  - Allowed branch (main/master or DEV_LEAD_UPDATE_BRANCH)
 *  - Clean working tree (git status --porcelain empty)
 *  - git fetch --quiet + git merge --ff-only only (refuses diverged branches)
 *  - Re-runs install.sh using options stored in .install-meta.json
 */
export async function applyUpdate(
  devLeadHome,
  {
    remote = 'origin',
    onBeforeRestart = null,
    forceSync = false,
    timeoutMs = DEFAULT_APPLY_TIMEOUT_MS,
    restartDelayMs = DEFAULT_RESTART_DELAY_MS,
    nowMs = Date.now(),
    repoDir: overrideRepoDir = '',
  } = {},
) {
  const lockKey = devLeadHome ? resolvePath(devLeadHome) : '__default__';
  if (inFlightApplies.has(lockKey)) {
    return {
      ok: false,
      status: 'in_progress',
      fromCommit: '',
      toCommit: '',
      fromVersion: '',
      toVersion: '',
      restartRecommended: false,
      error: 'An update is already in progress',
    };
  }

  inFlightApplies.add(lockKey);
  try {
    if (!SAFE_REMOTE_RE.test(remote || '')) {
      return {
        ok: false,
        status: 'error',
        fromCommit: '',
        toCommit: '',
        fromVersion: '',
        toVersion: '',
        restartRecommended: false,
        error: `Invalid git remote name: ${remote}`,
      };
    }

    const meta = readInstallMeta(devLeadHome);
    const repoDir = resolveRepoDir(meta, overrideRepoDir);
    const local = await inspectLocalRepo(repoDir, meta, { timeoutMs });
    const fromCommit = local.installedCommit || local.localCommit;
    const fromVersion = local.installedVersion || local.localVersion;

    if (forceSync) {
      if (!repoDir || !existsSync(repoDir)) {
        return {
          ok: false,
          status: 'skipped_not_git',
          fromCommit,
          toCommit: local.localCommit,
          fromVersion,
          toVersion: local.localVersion,
          restartRecommended: false,
          error: 'Repository directory not found',
        };
      }
      const inst = await execInstallScript(repoDir, devLeadHome, meta);
      if (!inst.ok) {
        saveUpdateState(devLeadHome, {
          lastCheckedAtMs: nowMs,
          localCommit: local.localCommit,
          localVersion: local.localVersion,
          installedVersion: local.installedVersion,
          installedCommit: local.installedCommit,
          driftDetected: local.driftDetected,
          isClean: local.isClean,
          branch: local.branch,
          status: 'error',
          error: inst.error,
        });
        return {
          ok: false,
          status: 'error',
          fromCommit,
          toCommit: local.localCommit,
          fromVersion,
          toVersion: local.localVersion,
          restartRecommended: false,
          error: inst.error,
        };
      }
      const toVersion = readPluginVersion(join(repoDir, 'plugins', 'dev-lead-panel'));
      saveUpdateState(devLeadHome, {
        lastCheckedAtMs: nowMs,
        available: false,
        localCommit: local.localCommit,
        localVersion: toVersion,
        installedVersion: toVersion,
        installedCommit: local.localCommit,
        driftDetected: false,
        isClean: local.isClean,
        branch: local.branch,
        status: 'synced_local',
        error: '',
      });
      const result = {
        ok: true,
        status: 'synced_local',
        branch: local.branch,
        fromCommit,
        toCommit: local.localCommit,
        fromVersion,
        toVersion,
        restartRecommended: true,
      };
      scheduleRestartCallback(onBeforeRestart, result, restartDelayMs);
      return result;
    }

    if (!local.isGitRepo) {
      saveUpdateState(devLeadHome, {
        lastCheckedAtMs: nowMs,
        localVersion: local.localVersion,
        installedVersion: local.installedVersion,
        installedCommit: local.installedCommit,
        driftDetected: local.driftDetected,
        status: 'skipped_not_git',
        error: local.error,
      });
      return {
        ok: false,
        status: 'skipped_not_git',
        fromCommit,
        toCommit: '',
        fromVersion,
        toVersion: local.localVersion,
        restartRecommended: false,
        error: local.error,
      };
    }

    // Guardrail 1: Must be on allowed default branch (main/master or DEV_LEAD_UPDATE_BRANCH)
    const allowedBranches = getAllowedBranches();
    if (!local.branch || !allowedBranches.includes(local.branch)) {
      const errMsg = `Current branch '${local.branch || 'detached HEAD'}' is not in allowed branches (${allowedBranches.join(', ')})`;
      saveUpdateState(devLeadHome, {
        lastCheckedAtMs: nowMs,
        available: false,
        localCommit: local.localCommit,
        localVersion: local.localVersion,
        installedVersion: local.installedVersion,
        installedCommit: local.installedCommit,
        driftDetected: local.driftDetected,
        isClean: local.isClean,
        branch: local.branch,
        status: 'skipped_branch',
        error: errMsg,
      });
      return {
        ok: false,
        status: 'skipped_branch',
        branch: local.branch,
        isClean: local.isClean,
        fromCommit,
        toCommit: local.localCommit,
        fromVersion,
        toVersion: local.localVersion,
        restartRecommended: false,
        error: errMsg,
      };
    }

    // Guardrail 2: Working tree must be completely clean before any fetch/merge/sync
    if (local.isClean === false) {
      const errMsg = 'Working tree has uncommitted changes';
      saveUpdateState(devLeadHome, {
        lastCheckedAtMs: nowMs,
        available: local.driftDetected,
        localCommit: local.localCommit,
        localVersion: local.localVersion,
        installedVersion: local.installedVersion,
        installedCommit: local.installedCommit,
        driftDetected: local.driftDetected,
        isClean: false,
        branch: local.branch,
        status: 'skipped_dirty',
        error: errMsg,
      });
      return {
        ok: false,
        status: 'skipped_dirty',
        branch: local.branch,
        isClean: false,
        fromCommit,
        toCommit: local.localCommit,
        fromVersion,
        toVersion: local.localVersion,
        restartRecommended: false,
        error: errMsg,
      };
    }

    // Fetch & inspect remote diff
    const diff = await inspectRemoteDiff(repoDir, local.branch, remote, { timeoutMs });
    if (!diff.ok) {
      // If there is no remote configured at all, still allow local drift self-healing.
      if (diff.noRemote && local.driftDetected) {
        const inst = await execInstallScript(repoDir, devLeadHome, meta);
        if (!inst.ok) {
          saveUpdateState(devLeadHome, {
            lastCheckedAtMs: nowMs,
            localCommit: local.localCommit,
            localVersion: local.localVersion,
            installedVersion: local.installedVersion,
            installedCommit: local.installedCommit,
            driftDetected: true,
            isClean: true,
            branch: local.branch,
            status: 'error',
            error: inst.error,
          });
          return {
            ok: false,
            status: 'error',
            branch: local.branch,
            fromCommit,
            toCommit: local.localCommit,
            fromVersion,
            toVersion: local.localVersion,
            restartRecommended: false,
            error: inst.error,
          };
        }
        const toVersion = readPluginVersion(join(repoDir, 'plugins', 'dev-lead-panel'));
        saveUpdateState(devLeadHome, {
          lastCheckedAtMs: nowMs,
          available: false,
          localCommit: local.localCommit,
          localVersion: toVersion,
          installedVersion: toVersion,
          installedCommit: local.localCommit,
          driftDetected: false,
          isClean: true,
          branch: local.branch,
          status: 'synced_local',
          error: '',
        });
        const result = {
          ok: true,
          status: 'synced_local',
          branch: local.branch,
          fromCommit,
          toCommit: local.localCommit,
          fromVersion,
          toVersion,
          restartRecommended: true,
        };
        scheduleRestartCallback(onBeforeRestart, result, restartDelayMs);
        return result;
      }

      const failStatus = diff.noRemote ? 'skipped_no_remote' : 'offline';
      saveUpdateState(devLeadHome, {
        lastCheckedAtMs: nowMs,
        available: local.driftDetected,
        localCommit: local.localCommit,
        localVersion: local.localVersion,
        installedVersion: local.installedVersion,
        installedCommit: local.installedCommit,
        driftDetected: local.driftDetected,
        isClean: true,
        branch: local.branch,
        status: failStatus,
        error: diff.error,
      });
      return {
        ok: false,
        status: failStatus,
        branch: local.branch,
        fromCommit,
        toCommit: local.localCommit,
        fromVersion,
        toVersion: local.localVersion,
        restartRecommended: false,
        error: diff.error,
      };
    }

    // Guardrail 3: Refuse diverged / non-fast-forward branches
    if (diff.diverged) {
      const errMsg = 'Local branch has diverged from remote; fast-forward not possible';
      saveUpdateState(devLeadHome, {
        lastCheckedAtMs: nowMs,
        available: false,
        remoteCommit: diff.remoteCommit,
        remoteVersion: diff.remoteVersion,
        localCommit: local.localCommit,
        localVersion: local.localVersion,
        installedVersion: local.installedVersion,
        installedCommit: local.installedCommit,
        driftDetected: local.driftDetected,
        behindCount: diff.behindCount,
        aheadCount: diff.aheadCount,
        canFastForward: false,
        isClean: true,
        branch: local.branch,
        status: 'skipped_diverged',
        error: errMsg,
      });
      return {
        ok: false,
        status: 'skipped_diverged',
        branch: local.branch,
        behindCount: diff.behindCount,
        aheadCount: diff.aheadCount,
        fromCommit,
        toCommit: local.localCommit,
        fromVersion,
        toVersion: local.localVersion,
        restartRecommended: false,
        error: errMsg,
      };
    }

    // Fast-forward remote commits & resync plugin
    if (diff.behindCount > 0 && diff.canFastForward) {
      const mergeRes = await execGit(repoDir, ['merge', '--ff-only', diff.remoteCommit], { timeoutMs });
      if (!mergeRes.ok) {
        saveUpdateState(devLeadHome, {
          lastCheckedAtMs: nowMs,
          available: false,
          remoteCommit: diff.remoteCommit,
          localCommit: local.localCommit,
          localVersion: local.localVersion,
          installedVersion: local.installedVersion,
          installedCommit: local.installedCommit,
          driftDetected: local.driftDetected,
          behindCount: diff.behindCount,
          aheadCount: diff.aheadCount,
          canFastForward: false,
          isClean: true,
          branch: local.branch,
          status: 'skipped_diverged',
          error: mergeRes.error || 'git merge --ff-only failed',
        });
        return {
          ok: false,
          status: 'skipped_diverged',
          branch: local.branch,
          fromCommit,
          toCommit: local.localCommit,
          fromVersion,
          toVersion: local.localVersion,
          restartRecommended: false,
          error: mergeRes.error || 'git merge --ff-only failed',
        };
      }

      const headAfter = await execGit(repoDir, ['rev-parse', 'HEAD'], { timeoutMs });
      const toCommit = (headAfter.ok && headAfter.stdout) || diff.remoteCommit;
      const toVersion = readPluginVersion(join(repoDir, 'plugins', 'dev-lead-panel'));
      const inst = await execInstallScript(repoDir, devLeadHome, meta);
      if (!inst.ok) {
        saveUpdateState(devLeadHome, {
          lastCheckedAtMs: nowMs,
          available: true,
          remoteCommit: diff.remoteCommit,
          localCommit: toCommit,
          localVersion: toVersion,
          installedVersion: local.installedVersion,
          installedCommit: local.installedCommit,
          driftDetected: !meta?.linkPlugin,
          isClean: true,
          branch: local.branch,
          status: 'error',
          error: inst.error,
        });
        return {
          ok: false,
          status: 'error',
          branch: local.branch,
          fromCommit,
          toCommit,
          fromVersion,
          toVersion,
          restartRecommended: false,
          error: inst.error,
        };
      }

      saveUpdateState(devLeadHome, {
        lastCheckedAtMs: nowMs,
        available: false,
        remoteCommit: toCommit,
        remoteVersion: toVersion,
        localCommit: toCommit,
        localVersion: toVersion,
        installedVersion: toVersion,
        installedCommit: toCommit,
        driftDetected: false,
        behindCount: 0,
        aheadCount: 0,
        canFastForward: false,
        isClean: true,
        branch: local.branch,
        status: 'updated',
        error: '',
      });

      const result = {
        ok: true,
        status: 'updated',
        branch: local.branch,
        fromCommit,
        toCommit,
        fromVersion,
        toVersion,
        restartRecommended: true,
      };
      scheduleRestartCallback(onBeforeRestart, result, restartDelayMs);
      return result;
    }

    // No remote commits; self-heal local plugin copy drift if detected
    if (local.driftDetected) {
      const inst = await execInstallScript(repoDir, devLeadHome, meta);
      if (!inst.ok) {
        saveUpdateState(devLeadHome, {
          lastCheckedAtMs: nowMs,
          available: true,
          remoteCommit: diff.remoteCommit,
          localCommit: local.localCommit,
          localVersion: local.localVersion,
          installedVersion: local.installedVersion,
          installedCommit: local.installedCommit,
          driftDetected: true,
          isClean: true,
          branch: local.branch,
          status: 'error',
          error: inst.error,
        });
        return {
          ok: false,
          status: 'error',
          branch: local.branch,
          fromCommit,
          toCommit: local.localCommit,
          fromVersion,
          toVersion: local.localVersion,
          restartRecommended: false,
          error: inst.error,
        };
      }

      const toVersion = readPluginVersion(join(repoDir, 'plugins', 'dev-lead-panel'));
      saveUpdateState(devLeadHome, {
        lastCheckedAtMs: nowMs,
        available: false,
        remoteCommit: diff.remoteCommit,
        remoteVersion: '',
        localCommit: local.localCommit,
        localVersion: toVersion,
        installedVersion: toVersion,
        installedCommit: local.localCommit,
        driftDetected: false,
        behindCount: 0,
        aheadCount: diff.aheadCount,
        canFastForward: false,
        isClean: true,
        branch: local.branch,
        status: 'synced_local',
        error: '',
      });

      const result = {
        ok: true,
        status: 'synced_local',
        branch: local.branch,
        fromCommit,
        toCommit: local.localCommit,
        fromVersion,
        toVersion,
        restartRecommended: true,
      };
      scheduleRestartCallback(onBeforeRestart, result, restartDelayMs);
      return result;
    }

    saveUpdateState(devLeadHome, {
      lastCheckedAtMs: nowMs,
      available: false,
      remoteCommit: diff.remoteCommit,
      remoteVersion: '',
      localCommit: local.localCommit,
      localVersion: local.localVersion,
      installedVersion: local.installedVersion,
      installedCommit: local.installedCommit,
      driftDetected: false,
      behindCount: 0,
      aheadCount: diff.aheadCount,
      canFastForward: false,
      isClean: true,
      branch: local.branch,
      status: 'up_to_date',
      error: '',
    });

    return {
      ok: true,
      status: 'up_to_date',
      branch: local.branch,
      fromCommit,
      toCommit: local.localCommit,
      fromVersion,
      toVersion: local.localVersion,
      restartRecommended: false,
    };
  } catch (err) {
    return {
      ok: false,
      status: 'error',
      fromCommit: '',
      toCommit: '',
      fromVersion: '',
      toVersion: '',
      restartRecommended: false,
      error: err?.message || String(err),
    };
  } finally {
    inFlightApplies.delete(lockKey);
  }
}

// ---------- Background Scheduler ----------

/**
 * Create an unref()'d periodic auto-update scheduler.
 *
 * - `notify` mode: calls `onUpdateReady(status)` whenever an update or local drift is detected.
 * - `auto` mode: automatically applies safe fast-forward updates (or local drift sync)
 *   when `!hasActiveUndoOrBusy()`, and triggers `onRequestRestart(result)` once idle.
 */
export function createAutoUpdateScheduler({
  devLeadHome,
  hasActiveUndoOrBusy = () => false,
  onUpdateReady = null,
  onRequestRestart = null,
  intervalMs = DEFAULT_CHECK_THROTTLE_MS,
  initialDelayMs = 15_000,
  busyRetryMs = 5_000,
  restartDelayMs = DEFAULT_RESTART_DELAY_MS,
  remote = 'origin',
  throttleMs = null,
  requireInstallMeta = false,
  autoStart = true,
} = {}) {
  let stopped = false;
  let running = false;
  let initialTimer = null;
  let intervalTimer = null;
  let busyRetryTimer = null;
  let restartRetryTimer = null;
  let lastStatus = null;

  const effectiveInterval = Number.isFinite(intervalMs) && intervalMs > 0 ? intervalMs : DEFAULT_CHECK_THROTTLE_MS;
  const effectiveThrottle =
    typeof throttleMs === 'number' && Number.isFinite(throttleMs) && throttleMs >= 0
      ? throttleMs
      : Math.max(0, Math.min(DEFAULT_CHECK_THROTTLE_MS, effectiveInterval - 1000));

  function isBusy() {
    try {
      return Boolean(typeof hasActiveUndoOrBusy === 'function' && hasActiveUndoOrBusy());
    } catch {
      return false;
    }
  }

  function safeInvoke(fn, arg) {
    if (typeof fn !== 'function') return;
    try {
      Promise.resolve(fn(arg)).catch(() => {});
    } catch {
      // Isolate callback errors from scheduler loop.
    }
  }

  function clearTimer(timer) {
    if (timer) clearTimeout(timer);
    return null;
  }

  function triggerRestartWhenIdle(result) {
    if (stopped || typeof onRequestRestart !== 'function') return;
    if (!isBusy()) {
      safeInvoke(onRequestRestart, result);
      return;
    }
    restartRetryTimer = clearTimer(restartRetryTimer);
    restartRetryTimer = setTimeout(() => {
      restartRetryTimer = null;
      triggerRestartWhenIdle(result);
    }, Math.max(50, busyRetryMs));
    restartRetryTimer.unref?.();
  }

  function scheduleBusyRetry() {
    if (stopped || busyRetryTimer) return;
    busyRetryTimer = setTimeout(() => {
      busyRetryTimer = null;
      runTick({ force: false }).catch(() => {});
    }, Math.max(50, busyRetryMs));
    busyRetryTimer.unref?.();
  }

  async function runTick({ force = false } = {}) {
    if (stopped || running) return lastStatus;
    running = true;
    try {
      const mode = resolveAutoUpdateMode(devLeadHome);
      if (mode === 'off') {
        lastStatus = { ...createEmptyUpdateState(), mode: 'off', skipped: true, status: 'off' };
        return lastStatus;
      }

      if (requireInstallMeta) {
        const meta = readInstallMeta(devLeadHome);
        if (!meta || !meta.repoDir || !existsSync(meta.repoDir)) {
          lastStatus = {
            ...createEmptyUpdateState(),
            mode,
            skipped: true,
            cached: false,
            status: 'skipped_no_meta',
          };
          return lastStatus;
        }
      }

      const status = await checkForUpdates(devLeadHome, {
        force,
        throttleMs: effectiveThrottle,
        remote,
      });
      lastStatus = status;
      if (stopped) return status;

      if (mode === 'notify') {
        if (status.available) {
          safeInvoke(onUpdateReady, status);
        }
        return status;
      }

      // mode === 'auto'
      const safeRemoteUpdate = Boolean(status.behindCount > 0 && status.canFastForward && status.isClean === true);
      const safeLocalDrift = Boolean(status.driftDetected && status.isClean === true);
      if (safeRemoteUpdate || safeLocalDrift) {
        if (isBusy()) {
          const deferred = { ...status, deferredBusy: true };
          lastStatus = deferred;
          safeInvoke(onUpdateReady, deferred);
          scheduleBusyRetry();
          return deferred;
        }

        const applyResult = await applyUpdate(devLeadHome, {
          remote,
          restartDelayMs,
          onBeforeRestart: onRequestRestart
            ? (res) => {
                triggerRestartWhenIdle(res);
              }
            : null,
        });
        lastStatus = applyResult;
        return applyResult;
      }

      if (status.available) {
        safeInvoke(onUpdateReady, status);
      }
      return status;
    } catch {
      return lastStatus;
    } finally {
      running = false;
    }
  }

  function start() {
    if (stopped) return;
    if (!intervalTimer) {
      intervalTimer = setInterval(() => {
        runTick({ force: false }).catch(() => {});
      }, effectiveInterval);
      intervalTimer.unref?.();
    }
    if (!initialTimer && Number.isFinite(initialDelayMs) && initialDelayMs >= 0) {
      initialTimer = setTimeout(() => {
        initialTimer = null;
        runTick({ force: false }).catch(() => {});
      }, initialDelayMs);
      initialTimer.unref?.();
    }
  }

  function stop() {
    stopped = true;
    initialTimer = clearTimer(initialTimer);
    busyRetryTimer = clearTimer(busyRetryTimer);
    restartRetryTimer = clearTimer(restartRetryTimer);
    if (intervalTimer) {
      clearInterval(intervalTimer);
      intervalTimer = null;
    }
  }

  if (autoStart) {
    start();
  }

  return {
    start,
    stop,
    close: stop,
    checkNow: ({ force = true } = {}) => runTick({ force }),
    getLastStatus: () => lastStatus,
    isRunning: () => running,
  };
}
