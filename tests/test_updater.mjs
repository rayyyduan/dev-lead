/**
 * Comprehensive zero-dependency Node test suite for the dev-lead auto-update engine core:
 *  - install.sh atomic .install-meta.json (0600)
 *  - update.sh CLI (--check, --json, --force-sync, guardrails, drift sync)
 *  - lib/infra/updater.mjs (resolveAutoUpdateMode, readInstallMeta, loadUpdateState,
 *    saveUpdateState, checkForUpdates, applyUpdate, createAutoUpdateScheduler)
 */

import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import {
  chmodSync,
  copyFileSync,
  existsSync,
  lstatSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  realpathSync,
  rmSync,
  statSync,
  writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

import {
  applyUpdate,
  checkForUpdates,
  createAutoUpdateScheduler,
  loadUpdateState,
  readInstallMeta,
  resolveAutoUpdateMode,
  saveUpdateState,
} from '../plugins/dev-lead-panel/sidecars/panel/lib/infra/updater.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = resolve(__dirname, '..');
const INSTALL_SH_SRC = join(REPO_ROOT, 'install.sh');
const UPDATE_SH_SRC = join(REPO_ROOT, 'update.sh');

function git(cwd, args) {
  return execFileSync('git', ['-C', cwd, ...args], {
    encoding: 'utf-8',
    env: { ...process.env, GIT_TERMINAL_PROMPT: '0' },
  }).trim();
}

function gitCommit(cwd, message) {
  return execFileSync(
    'git',
    ['-C', cwd, '-c', 'user.name=DevLead Test', '-c', 'user.email=test@devlead.local', 'commit', '-m', message],
    {
      encoding: 'utf-8',
      env: { ...process.env, GIT_TERMINAL_PROMPT: '0' },
    },
  ).trim();
}

function writeRepoFixtureFiles(dir, { version = '0.3.0', marker = 'v0.3.0-initial' } = {}) {
  mkdirSync(join(dir, 'skills', 'dev-lead'), { recursive: true });
  mkdirSync(join(dir, 'hooks'), { recursive: true });
  mkdirSync(join(dir, 'plugins', 'dev-lead-panel', 'sidecars', 'panel'), { recursive: true });

  copyFileSync(INSTALL_SH_SRC, join(dir, 'install.sh'));
  chmodSync(join(dir, 'install.sh'), 0o755);
  copyFileSync(UPDATE_SH_SRC, join(dir, 'update.sh'));
  chmodSync(join(dir, 'update.sh'), 0o755);

  writeFileSync(join(dir, 'skills', 'dev-lead', 'SKILL.md'), `# dev-lead (${version})\n`, 'utf-8');
  writeFileSync(
    join(dir, 'hooks', 'dev-lead-hook.py'),
    '#!/usr/bin/env python3\nimport sys\nprint("{}")\n',
    'utf-8',
  );
  chmodSync(join(dir, 'hooks', 'dev-lead-hook.py'), 0o755);
  writeFileSync(
    join(dir, 'plugins', 'dev-lead-panel', 'plugin.json'),
    `${JSON.stringify({ name: 'dev-lead-panel', version }, null, 2)}\n`,
    'utf-8',
  );
  writeFileSync(
    join(dir, 'plugins', 'dev-lead-panel', 'sidecars', 'panel', 'server.mjs'),
    `#!/usr/bin/env node\nexport const MARKER = ${JSON.stringify(marker)};\n`,
    'utf-8',
  );
  chmodSync(join(dir, 'plugins', 'dev-lead-panel', 'sidecars', 'panel', 'server.mjs'), 0o755);
}

/**
 * Create an isolated sandbox with:
 *  - bare origin repo (`origin.git`)
 *  - upstream working clone (`upstream`) for pushing simulated remote releases
 *  - local installed clone (`local`)
 *  - sandboxed HOME (`home`) & DEV_LEAD_HOME (`home/.local/share/dev-lead`)
 */
function createSandbox({ initialVersion = '0.3.0', installFlags = [] } = {}) {
  const root = mkdtempSync(join(tmpdir(), 'dev-lead-updater-test-'));
  const bareOrigin = join(root, 'origin.git');
  const upstreamDir = join(root, 'upstream');
  const localRepo = join(root, 'local');
  const fakeHome = join(root, 'home');
  const devLeadHome = join(fakeHome, '.local', 'share', 'dev-lead');
  mkdirSync(fakeHome, { recursive: true });
  mkdirSync(bareOrigin, { recursive: true });
  mkdirSync(upstreamDir, { recursive: true });

  git(bareOrigin, ['init', '--bare', '--initial-branch=main']);
  git(upstreamDir, ['init', '-b', 'main']);
  writeRepoFixtureFiles(upstreamDir, { version: initialVersion, marker: `marker-${initialVersion}` });
  git(upstreamDir, ['add', '.']);
  gitCommit(upstreamDir, `chore: initial ${initialVersion}`);
  git(upstreamDir, ['remote', 'add', 'origin', bareOrigin]);
  git(upstreamDir, ['push', '-u', 'origin', 'main']);

  execFileSync('git', ['clone', '--quiet', bareOrigin, localRepo], { encoding: 'utf-8' });
  const initialCommit = git(localRepo, ['rev-parse', 'HEAD']);

  const sandboxEnv = (extra = {}) => {
    const env = {
      ...process.env,
      HOME: fakeHome,
      DEV_LEAD_HOME: devLeadHome,
      ...extra,
    };
    delete env.ANTIGRAVITY_CONFIG_DIR;
    delete env.DEV_LEAD_SKILL_DIR;
    delete env.DEV_LEAD_LINK_ALL_CLIENTS;
    delete env.DEV_LEAD_LINK_PLUGIN;
    delete env.DEV_LEAD_UPDATE_BRANCH;
    delete env.DEV_LEAD_UPDATE_REMOTE;
    delete env.DEV_LEAD_AUTO_UPDATE;
    return env;
  };

  const runInstall = (flags = installFlags, extraEnv = {}) =>
    execFileSync('bash', [join(localRepo, 'install.sh'), ...flags], {
      cwd: localRepo,
      env: sandboxEnv(extraEnv),
      encoding: 'utf-8',
    });

  const runUpdateCli = (args = [], extraEnv = {}) =>
    execFileSync('bash', [join(localRepo, 'update.sh'), ...args], {
      cwd: localRepo,
      env: sandboxEnv(extraEnv),
      encoding: 'utf-8',
    });

  const pushUpstreamRelease = ({ version, marker, message }) => {
    writeFileSync(
      join(upstreamDir, 'plugins', 'dev-lead-panel', 'plugin.json'),
      `${JSON.stringify({ name: 'dev-lead-panel', version }, null, 2)}\n`,
      'utf-8',
    );
    writeFileSync(
      join(upstreamDir, 'plugins', 'dev-lead-panel', 'sidecars', 'panel', 'server.mjs'),
      `#!/usr/bin/env node\nexport const MARKER = ${JSON.stringify(marker || `marker-${version}`)};\n`,
      'utf-8',
    );
    git(upstreamDir, ['add', '.']);
    gitCommit(upstreamDir, message || `release: v${version}`);
    git(upstreamDir, ['push', '--quiet', 'origin', 'main']);
    return git(upstreamDir, ['rev-parse', 'HEAD']);
  };

  runInstall(installFlags);

  return {
    root,
    bareOrigin,
    upstreamDir,
    localRepo,
    fakeHome,
    devLeadHome,
    configDir: join(fakeHome, '.gemini', 'config'),
    pluginDst: join(fakeHome, '.gemini', 'config', 'plugins', 'dev-lead-panel'),
    initialCommit,
    runInstall,
    runUpdateCli,
    pushUpstreamRelease,
    cleanup() {
      rmSync(root, { recursive: true, force: true });
    },
  };
}

function withEnv(overrides, fn) {
  const saved = {};
  for (const [k, v] of Object.entries(overrides)) {
    saved[k] = Object.hasOwn(process.env, k) ? process.env[k] : undefined;
    if (v === undefined) delete process.env[k];
    else process.env[k] = v;
  }
  const restore = () => {
    for (const [k, v] of Object.entries(saved)) {
      if (v === undefined) delete process.env[k];
      else process.env[k] = v;
    }
  };
  try {
    const out = fn();
    if (out && typeof out.then === 'function') {
      return out.finally(restore);
    }
    restore();
    return out;
  } catch (err) {
    restore();
    throw err;
  }
}

describe('install.sh .install-meta.json persistence', () => {
  test('writes atomic 0600 .install-meta.json with repo/version/commit/options and handles non-git dirs', () => {
    const sb = createSandbox({ initialVersion: '0.3.0' });
    try {
      const metaPath = join(sb.devLeadHome, '.install-meta.json');
      assert.equal(existsSync(metaPath), true);
      assert.equal(statSync(metaPath).mode & 0o777, 0o600);

      const meta = readInstallMeta(sb.devLeadHome);
      assert.ok(meta);
      assert.equal(meta.repoDir, realpathSync(sb.localRepo));
      assert.equal(meta.configDir, join(sb.fakeHome, '.gemini', 'config'));
      assert.equal(meta.skillDst, join(sb.fakeHome, '.agents', 'skills', 'dev-lead'));
      assert.equal(meta.linkAllClients, false);
      assert.equal(meta.linkPlugin, false);
      assert.equal(meta.installedVersion, '0.3.0');
      assert.equal(meta.installedCommit, sb.initialCommit);
      assert.match(meta.installedAt, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/);

      // Re-run with --all-clients --link-plugin and confirm flags update cleanly.
      sb.runInstall(['--all-clients', '--link-plugin']);
      const metaLinked = readInstallMeta(sb.devLeadHome);
      assert.equal(metaLinked.linkAllClients, true);
      assert.equal(metaLinked.linkPlugin, true);
      assert.equal(statSync(metaPath).mode & 0o777, 0o600);

      // Non-git tarball directory writes empty installedCommit.
      const nonGitDir = join(sb.root, 'tarball-copy');
      const nonGitHome = join(sb.root, 'non-git-dev-lead-home');
      writeRepoFixtureFiles(nonGitDir, { version: '0.9.9' });
      execFileSync('bash', [join(nonGitDir, 'install.sh')], {
        cwd: nonGitDir,
        env: {
          ...process.env,
          HOME: sb.fakeHome,
          DEV_LEAD_HOME: nonGitHome,
        },
        encoding: 'utf-8',
      });
      const nonGitMeta = readInstallMeta(nonGitHome);
      assert.equal(nonGitMeta.installedVersion, '0.9.9');
      assert.equal(nonGitMeta.installedCommit, '');
      assert.equal(statSync(join(nonGitHome, '.install-meta.json')).mode & 0o777, 0o600);
    } finally {
      sb.cleanup();
    }
  });
});

describe('resolveAutoUpdateMode policy resolution', () => {
  test('resolves notify/auto/off from DEV_LEAD_AUTO_UPDATE and preferences.md with notify fallback', () => {
    const root = mkdtempSync(join(tmpdir(), 'dev-lead-policy-test-'));
    try {
      withEnv({ DEV_LEAD_AUTO_UPDATE: undefined }, () => {
        assert.equal(resolveAutoUpdateMode(root), 'notify');

        writeFileSync(join(root, 'preferences.md'), '# Prefs\n- 自动更新：auto\n', 'utf-8');
        assert.equal(resolveAutoUpdateMode(root), 'auto');

        writeFileSync(join(root, 'preferences.md'), '# Prefs\n- 自动更新: `off`\n', 'utf-8');
        assert.equal(resolveAutoUpdateMode(root), 'off');

        writeFileSync(join(root, 'preferences.md'), '# Prefs\nauto_update: notify\n', 'utf-8');
        assert.equal(resolveAutoUpdateMode(root), 'notify');

        writeFileSync(join(root, 'preferences.md'), '# Prefs\n- **自动更新**：auto\n', 'utf-8');
        assert.equal(resolveAutoUpdateMode(root), 'auto');

        writeFileSync(join(root, 'preferences.md'), '# Prefs\n- 自动更新：bogus_mode\n', 'utf-8');
        assert.equal(resolveAutoUpdateMode(root), 'notify');
      });

      writeFileSync(join(root, 'preferences.md'), '# Prefs\n- 自动更新：auto\n', 'utf-8');
      withEnv({ DEV_LEAD_AUTO_UPDATE: 'off' }, () => {
        assert.equal(resolveAutoUpdateMode(root), 'off');
      });
      withEnv({ DEV_LEAD_AUTO_UPDATE: 'NOTIFY' }, () => {
        assert.equal(resolveAutoUpdateMode(root), 'notify');
      });
      withEnv({ DEV_LEAD_AUTO_UPDATE: 'invalid' }, () => {
        assert.equal(resolveAutoUpdateMode(root), 'auto');
      });
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });
});

describe('checkForUpdates remote detection, 12h throttle cache, off mode & dirty guardrail', () => {
  test('detects remote commits, honors 12h throttle cache, respects off mode, and refuses dirty worktree', async () => {
    const sb = createSandbox({ initialVersion: '0.3.0' });
    try {
      await withEnv({ DEV_LEAD_AUTO_UPDATE: 'off' }, async () => {
        const offRes = await checkForUpdates(sb.devLeadHome);
        assert.equal(offRes.mode, 'off');
        assert.equal(offRes.skipped, true);
      });

      await withEnv({ DEV_LEAD_AUTO_UPDATE: 'notify' }, async () => {
        const commit1 = sb.pushUpstreamRelease({ version: '0.3.1', marker: 'v0.3.1' });
        const t0 = 1_760_000_000_000;

        const first = await checkForUpdates(sb.devLeadHome, { nowMs: t0 });
        assert.equal(first.cached, false);
        assert.equal(first.skipped, false);
        assert.equal(first.available, true);
        assert.equal(first.status, 'update_available');
        assert.equal(first.behindCount, 1);
        assert.equal(first.remoteCommit, commit1);
        assert.equal(first.remoteVersion, '0.3.1');
        assert.equal(first.localCommit, sb.initialCommit);
        assert.equal(first.canFastForward, true);
        assert.equal(first.isClean, true);
        assert.equal(first.branch, 'main');
        assert.equal(first.driftDetected, false);

        // Persisted .update-check.json has 0600 permissions and loads cleanly.
        const cacheFile = join(sb.devLeadHome, '.update-check.json');
        assert.equal(statSync(cacheFile).mode & 0o777, 0o600);
        assert.equal(loadUpdateState(sb.devLeadHome).remoteCommit, commit1);

        // Push another commit; within 12h throttle, checkForUpdates returns cached commit1.
        const commit2 = sb.pushUpstreamRelease({ version: '0.3.2', marker: 'v0.3.2' });
        const throttled = await checkForUpdates(sb.devLeadHome, { nowMs: t0 + 3600 * 1000 });
        assert.equal(throttled.cached, true);
        assert.equal(throttled.remoteCommit, commit1);
        assert.equal(throttled.behindCount, 1);

        // force: true bypasses 12h throttle and fetches commit2.
        const forced = await checkForUpdates(sb.devLeadHome, { force: true, nowMs: t0 + 3600 * 1000 });
        assert.equal(forced.cached, false);
        assert.equal(forced.remoteCommit, commit2);
        assert.equal(forced.remoteVersion, '0.3.2');
        assert.equal(forced.behindCount, 2);

        // Dirty working tree is flagged as skipped_dirty and refused by both applyUpdate and update.sh.
        writeFileSync(join(sb.localRepo, 'UNCOMMITTED.txt'), 'wip\n', 'utf-8');
        const dirtyCheck = await checkForUpdates(sb.devLeadHome, { force: true, nowMs: t0 + 7200 * 1000 });
        assert.equal(dirtyCheck.isClean, false);
        assert.equal(dirtyCheck.status, 'skipped_dirty');
        assert.equal(dirtyCheck.behindCount, 2);

        const dirtyApply = await applyUpdate(sb.devLeadHome);
        assert.equal(dirtyApply.ok, false);
        assert.equal(dirtyApply.status, 'skipped_dirty');
        assert.equal(dirtyApply.restartRecommended, false);
        assert.equal(git(sb.localRepo, ['rev-parse', 'HEAD']), sb.initialCommit);

        const dirtyCli = JSON.parse(sb.runUpdateCli(['--json']));
        assert.equal(dirtyCli.ok, false);
        assert.equal(dirtyCli.status, 'skipped_dirty');
        assert.equal(git(sb.localRepo, ['rev-parse', 'HEAD']), sb.initialCommit);
      });
    } finally {
      sb.cleanup();
    }
  });

  test('degrades silently without throwing when remote is unreachable/offline', async () => {
    const sb = createSandbox({ initialVersion: '0.3.0' });
    try {
      git(sb.localRepo, ['remote', 'set-url', 'origin', join(sb.root, 'does-not-exist.git')]);
      const res = await checkForUpdates(sb.devLeadHome, { force: true });
      assert.equal(res.status, 'offline');
      assert.equal(res.available, false);
      assert.ok(res.error.length > 0);
      assert.equal(loadUpdateState(sb.devLeadHome).status, 'offline');
    } finally {
      sb.cleanup();
    }
  });
});

describe('applyUpdate and update.sh fast-forward pull + plugin resync', () => {
  test('applyUpdate performs real ff-only pull, syncs copied plugin, updates meta & triggers delayed onBeforeRestart', async () => {
    const sb = createSandbox({ initialVersion: '0.3.0', installFlags: ['--all-clients'] });
    try {
      const commitV4 = sb.pushUpstreamRelease({ version: '0.4.0', marker: 'marker-v0.4.0-live' });

      let restartPayload = null;
      let restartDelayObservedMs = -1;
      const startMs = Date.now();
      let resolveRestart;
      const restartPromise = new Promise((r) => {
        resolveRestart = r;
      });

      const res = await applyUpdate(sb.devLeadHome, {
        restartDelayMs: 120,
        onBeforeRestart(payload) {
          restartPayload = payload;
          restartDelayObservedMs = Date.now() - startMs;
          resolveRestart();
        },
      });

      // Callback must NOT have run synchronously before applyUpdate returned.
      assert.equal(restartPayload, null);
      assert.equal(res.ok, true);
      assert.equal(res.status, 'updated');
      assert.equal(res.fromCommit, sb.initialCommit);
      assert.equal(res.toCommit, commitV4);
      assert.equal(res.fromVersion, '0.3.0');
      assert.equal(res.toVersion, '0.4.0');
      assert.equal(res.restartRecommended, true);

      // Verify git HEAD, copied plugin files, .install-meta.json, preserved --all-clients & .update-check.json.
      assert.equal(git(sb.localRepo, ['rev-parse', 'HEAD']), commitV4);
      const installedPluginJson = JSON.parse(readFileSync(join(sb.pluginDst, 'plugin.json'), 'utf-8'));
      assert.equal(installedPluginJson.version, '0.4.0');
      assert.match(readFileSync(join(sb.pluginDst, 'sidecars', 'panel', 'server.mjs'), 'utf-8'), /marker-v0\.4\.0-live/);

      const updatedMeta = readInstallMeta(sb.devLeadHome);
      assert.equal(updatedMeta.installedVersion, '0.4.0');
      assert.equal(updatedMeta.installedCommit, commitV4);
      assert.equal(updatedMeta.linkAllClients, true);
      assert.equal(updatedMeta.linkPlugin, false);
      assert.equal(lstatSync(join(sb.fakeHome, '.codex', 'skills', 'dev-lead')).isSymbolicLink(), true);

      const savedState = loadUpdateState(sb.devLeadHome);
      assert.equal(savedState.status, 'updated');
      assert.equal(savedState.available, false);
      assert.equal(savedState.localCommit, commitV4);

      await restartPromise;
      assert.equal(restartPayload.toCommit, commitV4);
      assert.ok(restartDelayObservedMs >= 90, `expected delayed restart callback, got ${restartDelayObservedMs}ms`);
    } finally {
      sb.cleanup();
    }
  });

  test('update.sh --check is read-only and update.sh --json fast-forwards + syncs plugin + reports up_to_date', () => {
    const sb = createSandbox({ initialVersion: '0.3.0' });
    try {
      const commitV5 = sb.pushUpstreamRelease({ version: '0.5.0', marker: 'marker-v0.5.0-cli' });

      // --check must not modify working tree or installed copy.
      const checkOut = JSON.parse(sb.runUpdateCli(['--check', '--json']));
      assert.equal(checkOut.ok, true);
      assert.equal(checkOut.status, 'update_available');
      assert.equal(checkOut.behindCount, 1);
      assert.equal(checkOut.canFastForward, true);
      assert.equal(checkOut.remoteCommit, commitV5);
      assert.equal(checkOut.remoteVersion, '0.5.0');
      assert.equal(git(sb.localRepo, ['rev-parse', 'HEAD']), sb.initialCommit);
      assert.equal(JSON.parse(readFileSync(join(sb.pluginDst, 'plugin.json'), 'utf-8')).version, '0.3.0');

      // Apply via update.sh --json
      const applyOut = JSON.parse(sb.runUpdateCli(['--json']));
      assert.equal(applyOut.ok, true);
      assert.equal(applyOut.status, 'updated');
      assert.equal(applyOut.fromCommit, sb.initialCommit);
      assert.equal(applyOut.toCommit, commitV5);
      assert.equal(applyOut.fromVersion, '0.3.0');
      assert.equal(applyOut.toVersion, '0.5.0');
      assert.equal(applyOut.restartRecommended, true);

      assert.equal(git(sb.localRepo, ['rev-parse', 'HEAD']), commitV5);
      assert.equal(JSON.parse(readFileSync(join(sb.pluginDst, 'plugin.json'), 'utf-8')).version, '0.5.0');
      assert.equal(readInstallMeta(sb.devLeadHome).installedCommit, commitV5);

      // Re-running when up to date returns up_to_date with restartRecommended: false
      const upToDate = JSON.parse(sb.runUpdateCli(['--json']));
      assert.equal(upToDate.ok, true);
      assert.equal(upToDate.status, 'up_to_date');
      assert.equal(upToDate.restartRecommended, false);
    } finally {
      sb.cleanup();
    }
  });
});

describe('Local drift detection and synced_local self-healing', () => {
  test('detects local manual commit ahead of installed copy and heals via applyUpdate, update.sh & --force-sync', async () => {
    const sb = createSandbox({ initialVersion: '0.3.0' });
    try {
      // Manual local commit on main (not pushed to origin)
      writeFileSync(
        join(sb.localRepo, 'plugins', 'dev-lead-panel', 'plugin.json'),
        `${JSON.stringify({ name: 'dev-lead-panel', version: '0.3.5' }, null, 2)}\n`,
        'utf-8',
      );
      git(sb.localRepo, ['add', '.']);
      gitCommit(sb.localRepo, 'feat: local uncommitted-to-origin bump 0.3.5');
      const localCommit1 = git(sb.localRepo, ['rev-parse', 'HEAD']);

      const chk = await checkForUpdates(sb.devLeadHome, { force: true });
      assert.equal(chk.behindCount, 0);
      assert.equal(chk.aheadCount, 1);
      assert.equal(chk.driftDetected, true);
      assert.equal(chk.available, true);
      assert.equal(chk.status, 'drift_detected');

      const cliCheck = JSON.parse(sb.runUpdateCli(['--check', '--json']));
      assert.equal(cliCheck.driftDetected, true);
      assert.equal(cliCheck.status, 'drift_detected');

      const healed = await applyUpdate(sb.devLeadHome);
      assert.equal(healed.ok, true);
      assert.equal(healed.status, 'synced_local');
      assert.equal(healed.fromCommit, sb.initialCommit);
      assert.equal(healed.toCommit, localCommit1);
      assert.equal(healed.fromVersion, '0.3.0');
      assert.equal(healed.toVersion, '0.3.5');
      assert.equal(healed.restartRecommended, true);
      assert.equal(JSON.parse(readFileSync(join(sb.pluginDst, 'plugin.json'), 'utf-8')).version, '0.3.5');
      assert.equal(readInstallMeta(sb.devLeadHome).installedCommit, localCommit1);

      // Second local commit healed via update.sh directly
      writeFileSync(
        join(sb.localRepo, 'plugins', 'dev-lead-panel', 'plugin.json'),
        `${JSON.stringify({ name: 'dev-lead-panel', version: '0.3.6' }, null, 2)}\n`,
        'utf-8',
      );
      git(sb.localRepo, ['add', '.']);
      gitCommit(sb.localRepo, 'feat: local bump 0.3.6');
      const localCommit2 = git(sb.localRepo, ['rev-parse', 'HEAD']);

      const cliHeal = JSON.parse(sb.runUpdateCli(['--json']));
      assert.equal(cliHeal.ok, true);
      assert.equal(cliHeal.status, 'synced_local');
      assert.equal(cliHeal.toCommit, localCommit2);
      assert.equal(cliHeal.toVersion, '0.3.6');
      assert.equal(cliHeal.restartRecommended, true);
      assert.equal(JSON.parse(readFileSync(join(sb.pluginDst, 'plugin.json'), 'utf-8')).version, '0.3.6');

      // --force-sync re-syncs without pulling even when upstream has a newer commit
      sb.pushUpstreamRelease({ version: '0.9.0', marker: 'upstream-v0.9.0' });
      const forceSyncOut = JSON.parse(sb.runUpdateCli(['--force-sync', '--json']));
      assert.equal(forceSyncOut.ok, true);
      assert.equal(forceSyncOut.status, 'synced_local');
      assert.equal(git(sb.localRepo, ['rev-parse', 'HEAD']), localCommit2);
      assert.equal(JSON.parse(readFileSync(join(sb.pluginDst, 'plugin.json'), 'utf-8')).version, '0.3.6');
    } finally {
      sb.cleanup();
    }
  });

  test('does not report local copy drift when installed with --link-plugin', async () => {
    const sb = createSandbox({ initialVersion: '0.3.0', installFlags: ['--link-plugin'] });
    try {
      writeFileSync(
        join(sb.localRepo, 'plugins', 'dev-lead-panel', 'plugin.json'),
        `${JSON.stringify({ name: 'dev-lead-panel', version: '0.3.9' }, null, 2)}\n`,
        'utf-8',
      );
      git(sb.localRepo, ['add', '.']);
      gitCommit(sb.localRepo, 'feat: local bump under symlink mode');

      const chk = await checkForUpdates(sb.devLeadHome, { force: true });
      assert.equal(chk.driftDetected, false);
      assert.equal(chk.status, 'up_to_date');
    } finally {
      sb.cleanup();
    }
  });
});

describe('Diverged branch & non-default branch safety guardrails', () => {
  test('safely refuses non-fast-forward diverged branches (skipped_diverged)', async () => {
    const sb = createSandbox({ initialVersion: '0.3.0' });
    try {
      // Local commit on main
      writeFileSync(join(sb.localRepo, 'LOCAL_ONLY.txt'), 'local-branch-work\n', 'utf-8');
      git(sb.localRepo, ['add', 'LOCAL_ONLY.txt']);
      gitCommit(sb.localRepo, 'feat: local diverged commit');
      const localHead = git(sb.localRepo, ['rev-parse', 'HEAD']);

      // Conflicting/parallel commit pushed to origin/main
      const remoteHead = sb.pushUpstreamRelease({ version: '0.4.0', marker: 'diverged-remote' });
      assert.notEqual(localHead, remoteHead);

      const chk = await checkForUpdates(sb.devLeadHome, { force: true });
      assert.equal(chk.aheadCount, 1);
      assert.equal(chk.behindCount, 1);
      assert.equal(chk.canFastForward, false);
      assert.equal(chk.available, false);
      assert.equal(chk.status, 'skipped_diverged');

      const applyRes = await applyUpdate(sb.devLeadHome);
      assert.equal(applyRes.ok, false);
      assert.equal(applyRes.status, 'skipped_diverged');
      assert.equal(applyRes.restartRecommended, false);
      assert.equal(git(sb.localRepo, ['rev-parse', 'HEAD']), localHead);

      const cliCheck = JSON.parse(sb.runUpdateCli(['--check', '--json']));
      assert.equal(cliCheck.available, false);
      assert.equal(cliCheck.status, 'skipped_diverged');

      const cliRes = JSON.parse(sb.runUpdateCli(['--json']));
      assert.equal(cliRes.ok, false);
      assert.equal(cliRes.status, 'skipped_diverged');
      assert.equal(cliRes.restartRecommended, false);
      assert.equal(git(sb.localRepo, ['rev-parse', 'HEAD']), localHead);
    } finally {
      sb.cleanup();
    }
  });

  test('refuses non-default branch unless overridden via DEV_LEAD_UPDATE_BRANCH', async () => {
    const sb = createSandbox({ initialVersion: '0.3.0' });
    try {
      git(sb.localRepo, ['checkout', '-b', 'feat/custom']);
      const skipped = await applyUpdate(sb.devLeadHome);
      assert.equal(skipped.ok, false);
      assert.equal(skipped.status, 'skipped_branch');

      const cliSkipped = JSON.parse(sb.runUpdateCli(['--json']));
      assert.equal(cliSkipped.ok, false);
      assert.equal(cliSkipped.status, 'skipped_branch');

      // Push branch to origin so DEV_LEAD_UPDATE_BRANCH=feat/custom can check it cleanly.
      git(sb.localRepo, ['push', '--quiet', '-u', 'origin', 'feat/custom']);
      await withEnv({ DEV_LEAD_UPDATE_BRANCH: 'feat/custom' }, async () => {
        const okRes = await applyUpdate(sb.devLeadHome);
        assert.equal(okRes.ok, true);
        assert.equal(okRes.status, 'up_to_date');
      });
    } finally {
      sb.cleanup();
    }
  });
});

describe('createAutoUpdateScheduler notify & auto idle-gated restart', () => {
  test('notify mode invokes onUpdateReady without auto-applying', async () => {
    const sb = createSandbox({ initialVersion: '0.3.0' });
    let scheduler = null;
    try {
      const commitV4 = sb.pushUpstreamRelease({ version: '0.4.0', marker: 'notify-v4' });
      const notified = [];
      let restartCalled = false;

      await withEnv({ DEV_LEAD_AUTO_UPDATE: 'notify' }, async () => {
        scheduler = createAutoUpdateScheduler({
          devLeadHome: sb.devLeadHome,
          intervalMs: 60_000,
          autoStart: false,
          onUpdateReady(st) {
            notified.push(st);
          },
          onRequestRestart() {
            restartCalled = true;
          },
        });
        await scheduler.checkNow({ force: true });
      });

      assert.equal(notified.length, 1);
      assert.equal(notified[0].remoteCommit, commitV4);
      assert.equal(restartCalled, false);
      assert.equal(git(sb.localRepo, ['rev-parse', 'HEAD']), sb.initialCommit);
    } finally {
      scheduler?.stop();
      sb.cleanup();
    }
  });

  test('auto mode defers while busy and auto-applies + restarts when idle', async () => {
    const sb = createSandbox({ initialVersion: '0.3.0' });
    let scheduler = null;
    try {
      const commitV4 = sb.pushUpstreamRelease({ version: '0.4.0', marker: 'auto-v4' });
      let busy = true;
      let deferredCount = 0;
      let restartResult = null;
      let resolveRestart;
      let rejectRestart;
      const restartPromise = new Promise((r, rej) => {
        resolveRestart = r;
        rejectRestart = rej;
      });
      // Keep event loop alive (like the live HTTP server does) while waiting for unref()'d retry timer.
      const guardTimer = setTimeout(() => rejectRestart(new Error('Timed out waiting for auto restart')), 5_000);

      try {
        await withEnv({ DEV_LEAD_AUTO_UPDATE: 'auto' }, async () => {
          scheduler = createAutoUpdateScheduler({
            devLeadHome: sb.devLeadHome,
            intervalMs: 60_000,
            busyRetryMs: 80,
            restartDelayMs: 40,
            autoStart: false,
            hasActiveUndoOrBusy: () => busy,
            onUpdateReady(st) {
              if (st.deferredBusy) deferredCount += 1;
            },
            onRequestRestart(res) {
              restartResult = res;
              resolveRestart();
            },
          });

          // First tick while busy: must NOT apply yet.
          const first = await scheduler.checkNow({ force: true });
          assert.equal(first.deferredBusy, true);
          assert.equal(deferredCount, 1);
          assert.equal(git(sb.localRepo, ['rev-parse', 'HEAD']), sb.initialCommit);
          assert.equal(restartResult, null);

          // Become idle: retry timer automatically applies update and triggers restart.
          busy = false;
          await restartPromise;
        });
      } finally {
        clearTimeout(guardTimer);
      }

      assert.ok(restartResult);
      assert.equal(restartResult.status, 'updated');
      assert.equal(restartResult.toCommit, commitV4);
      assert.equal(git(sb.localRepo, ['rev-parse', 'HEAD']), commitV4);
      assert.equal(JSON.parse(readFileSync(join(sb.pluginDst, 'plugin.json'), 'utf-8')).version, '0.4.0');
    } finally {
      scheduler?.stop();
      sb.cleanup();
    }
  });

  test('scheduler timers are unref()d and do not prevent Node process exit', () => {
    const updaterUrl = new URL('../plugins/dev-lead-panel/sidecars/panel/lib/infra/updater.mjs', import.meta.url).href;
    const out = execFileSync(
      process.execPath,
      [
        '--input-type=module',
        '-e',
        `import { createAutoUpdateScheduler } from ${JSON.stringify(updaterUrl)};
         createAutoUpdateScheduler({ devLeadHome: '', intervalMs: 600000, initialDelayMs: 600000 });
         console.log('exiting-cleanly');`,
      ],
      { encoding: 'utf-8', timeout: 3_000 },
    );
    assert.equal(out.trim(), 'exiting-cleanly');
  });

  test('saveUpdateState and loadUpdateState round-trip with 0600 permissions', () => {
    const root = mkdtempSync(join(tmpdir(), 'dev-lead-state-test-'));
    try {
      const saved = saveUpdateState(root, {
        lastCheckedAtMs: 123456789,
        available: true,
        remoteCommit: 'abc123',
        localCommit: 'def456',
        localVersion: '0.3.0',
        installedVersion: '0.3.0',
        driftDetected: false,
        status: 'update_available',
        error: '',
      });
      assert.equal(saved.remoteCommit, 'abc123');
      const loaded = loadUpdateState(root);
      assert.equal(loaded.lastCheckedAtMs, 123456789);
      assert.equal(loaded.available, true);
      assert.equal(loaded.remoteCommit, 'abc123');
      assert.equal(loaded.status, 'update_available');
      assert.equal(statSync(join(root, '.update-check.json')).mode & 0o777, 0o600);
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });
});
