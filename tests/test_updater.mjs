/**
 * Zero-dependency Node test suite for `lib/infra/updater-bridge.mjs` & `update.sh`:
 *   - install.sh atomic 0600 .install-meta.json & readInstallMeta
 *   - resolveAutoUpdateMode (DEV_LEAD_AUTO_UPDATE > preferences.md > notify)
 *   - isSupervisedMode detection (Antigravity supervisor vs standalone dev-lead-panel.sh)
 *   - checkForUpdates via update.sh --check --json (12h throttle cache, force, off, dirty, offline)
 *   - applyUpdate via update.sh --json (supervised restart vs standalone anti-suicide guarantee!)
 *   - local drift healing, diverged/branch guardrails, and unref()'d auto-update scheduler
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
  isSupervisedMode,
  loadUpdateState,
  readInstallMeta,
  resolveAutoUpdateMode,
  saveUpdateState,
} from '../plugins/dev-lead-panel/sidecars/panel/lib/infra/updater-bridge.mjs';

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
    { encoding: 'utf-8', env: { ...process.env, GIT_TERMINAL_PROMPT: '0' } },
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
  writeFileSync(join(dir, 'hooks', 'dev-lead-hook.py'), '#!/usr/bin/env python3\nprint("{}")\n', 'utf-8');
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

function createSandbox({ initialVersion = '0.3.0', installFlags = [] } = {}) {
  const root = mkdtempSync(join(tmpdir(), 'dev-lead-updater-bridge-'));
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
    const env = { ...process.env, HOME: fakeHome, DEV_LEAD_HOME: devLeadHome, ...extra };
    for (const k of [
      'ANTIGRAVITY_CONFIG_DIR',
      'CLAUDE_CONFIG_DIR',
      'CODEX_HOME',
      'DEV_LEAD_SKILL_DIR',
      'DEV_LEAD_LINK_ALL_CLIENTS',
      'DEV_LEAD_LINK_PLUGIN',
      'DEV_LEAD_UPDATE_BRANCH',
      'DEV_LEAD_UPDATE_REMOTE',
      'DEV_LEAD_AUTO_UPDATE',
      'DEV_LEAD_SUPERVISED',
      'ANTIGRAVITY_LS_ADDRESS',
      'ANTIGRAVITY_AGENTAPI_EXE',
      'ANTIGRAVITY_SIDECAR_APP_DATA_DIR',
      'ANTIGRAVITY_EXECUTABLE_DATA_DIR',
    ]) {
      if (!(k in extra)) delete env[k];
    }
    return env;
  };

  const runInstall = (flags = installFlags, extraEnv = {}) =>
    execFileSync('bash', [join(localRepo, 'install.sh'), ...flags], { cwd: localRepo, env: sandboxEnv(extraEnv), encoding: 'utf-8' });

  const runUpdateCli = (args = [], extraEnv = {}) =>
    execFileSync('bash', [join(localRepo, 'update.sh'), ...args], { cwd: localRepo, env: sandboxEnv(extraEnv), encoding: 'utf-8' });

  const pushUpstreamRelease = ({ version, marker, message }) => {
    writeFileSync(join(upstreamDir, 'plugins', 'dev-lead-panel', 'plugin.json'), `${JSON.stringify({ name: 'dev-lead-panel', version }, null, 2)}\n`);
    writeFileSync(join(upstreamDir, 'plugins', 'dev-lead-panel', 'sidecars', 'panel', 'server.mjs'), `#!/usr/bin/env node\nexport const MARKER = ${JSON.stringify(marker || `marker-${version}`)};\n`);
    git(upstreamDir, ['add', '.']);
    gitCommit(upstreamDir, message || `release: v${version}`);
    git(upstreamDir, ['push', '--quiet', 'origin', 'main']);
    return git(upstreamDir, ['rev-parse', 'HEAD']);
  };

  runInstall(installFlags);

  return {
    root,
    localRepo,
    fakeHome,
    devLeadHome,
    pluginDst: join(fakeHome, '.gemini', 'config', 'plugins', 'dev-lead-panel'),
    initialCommit,
    sandboxEnv,
    runInstall,
    runUpdateCli,
    pushUpstreamRelease,
    cleanup() { rmSync(root, { recursive: true, force: true }); },
  };
}

describe('updater-bridge.mjs — policy resolution, supervisor detection & metadata', () => {
  test('isSupervisedMode distinguishes standalone dev-lead-panel.sh from Antigravity supervisor', () => {
    assert.equal(isSupervisedMode({ ANTIGRAVITY_SIDECAR_WEB_PORT: '8080', ANTIGRAVITY_SIDECAR_UI_TOKEN: 'tok' }), false);
    assert.equal(isSupervisedMode({ ANTIGRAVITY_LS_ADDRESS: '127.0.0.1:9999' }), true);
    assert.equal(isSupervisedMode({ ANTIGRAVITY_AGENTAPI_EXE: '/usr/bin/ls' }), true);
    assert.equal(isSupervisedMode({ ANTIGRAVITY_LS_ADDRESS: '127.0.0.1:9999', DEV_LEAD_SUPERVISED: '0' }), false);
    assert.equal(isSupervisedMode({ DEV_LEAD_SUPERVISED: '1' }), true);
  });

  test('resolveAutoUpdateMode prioritizes DEV_LEAD_AUTO_UPDATE > local.md > preferences.md > notify', () => {
    const root = mkdtempSync(join(tmpdir(), 'dev-lead-policy-'));
    try {
      assert.equal(resolveAutoUpdateMode(root, {}), 'notify');
      writeFileSync(join(root, 'preferences.md'), '# Prefs\n- 自动更新：auto\n', 'utf-8');
      assert.equal(resolveAutoUpdateMode(root, {}), 'auto');
      assert.equal(resolveAutoUpdateMode(root, { DEV_LEAD_AUTO_UPDATE: 'off' }), 'off');
      assert.equal(resolveAutoUpdateMode(root, { DEV_LEAD_AUTO_UPDATE: 'invalid' }), 'auto');

      // local.md overrides preferences.md
      writeFileSync(join(root, 'local.md'), '# Local\n- 自动更新：off\n', 'utf-8');
      assert.equal(resolveAutoUpdateMode(root, {}), 'off');
      // ENV still overrides local.md
      assert.equal(resolveAutoUpdateMode(root, { DEV_LEAD_AUTO_UPDATE: 'notify' }), 'notify');
      // Invalid value in local.md falls back to preferences.md
      writeFileSync(join(root, 'local.md'), '# Local\n- 自动更新：bogus\n', 'utf-8');
      assert.equal(resolveAutoUpdateMode(root, {}), 'auto');

      rmSync(join(root, 'local.md'));
      writeFileSync(join(root, 'preferences.md'), '# Prefs\nauto_update: `off`\n', 'utf-8');
      assert.equal(resolveAutoUpdateMode(root, {}), 'off');
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });

  test('readInstallMeta, saveUpdateState, loadUpdateState, and checkForUpdates early guards work cross-platform', async () => {
    const root = mkdtempSync(join(tmpdir(), 'dev-lead-updater-meta-'));
    try {
      assert.equal(readInstallMeta(root), null);
      const noMeta = await checkForUpdates(root, { env: { DEV_LEAD_AUTO_UPDATE: 'notify' } });
      assert.equal(noMeta.status, 'skipped_no_meta');
      const offRes = await checkForUpdates(root, { env: { DEV_LEAD_AUTO_UPDATE: 'off' } });
      assert.equal(offRes.status, 'off');
      assert.equal(offRes.skipped, true);

      writeFileSync(
        join(root, '.install-meta.json'),
        JSON.stringify({ repoDir: join(root, 'missing-repo'), installedVersion: '0.7.0', installedCommit: 'abc123' }),
        'utf-8',
      );
      const meta = readInstallMeta(root);
      assert.equal(meta.installedVersion, '0.7.0');
      assert.equal(meta.installedCommit, 'abc123');
      const missingRepo = await checkForUpdates(root, { env: { DEV_LEAD_AUTO_UPDATE: 'notify' } });
      assert.equal(missingRepo.status, 'skipped_not_git');

      saveUpdateState(root, { lastCheckedAtMs: 12345, available: true, status: 'update_available', remoteCommit: 'abc' });
      const loaded = loadUpdateState(root);
      assert.equal(loaded.remoteCommit, 'abc');
      if (process.platform !== 'win32') {
        assert.equal(statSync(join(root, '.update-check.json')).mode & 0o777, 0o600);
      }
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });

  test(
    'readInstallMeta reads 0600 .install-meta.json generated by install.sh',
    { skip: process.platform === 'win32' ? 'Unix bash install.sh runs on POSIX' : false },
    () => {
      const sb = createSandbox({ initialVersion: '0.3.0' });
      try {
        const meta = readInstallMeta(sb.devLeadHome);
        assert.equal(meta.repoDir, realpathSync(sb.localRepo));
        assert.equal(meta.installedVersion, '0.3.0');
        assert.equal(meta.installedCommit, sb.initialCommit);

        saveUpdateState(sb.devLeadHome, { lastCheckedAtMs: 12345, available: true, status: 'update_available', remoteCommit: 'abc' });
        const loaded = loadUpdateState(sb.devLeadHome);
        assert.equal(loaded.remoteCommit, 'abc');
        assert.equal(statSync(join(sb.devLeadHome, '.update-check.json')).mode & 0o777, 0o600);
      } finally {
        sb.cleanup();
      }
    },
  );
});

describe(
  'updater-bridge.mjs — checkForUpdates & applyUpdate via update.sh --json',
  { skip: process.platform === 'win32' ? 'Unix bash install.sh/update.sh scripts run on POSIX' : false },
  () => {
  test('detects updates, honors 12h throttle cache, respects off mode, and refuses dirty worktree', async () => {
    const sb = createSandbox({ initialVersion: '0.3.0' });
    try {
      const offRes = await checkForUpdates(sb.devLeadHome, { env: sb.sandboxEnv({ DEV_LEAD_AUTO_UPDATE: 'off' }) });
      assert.equal(offRes.mode, 'off');
      assert.equal(offRes.skipped, true);

      const notifyEnv = sb.sandboxEnv({ DEV_LEAD_AUTO_UPDATE: 'notify' });
      const commit1 = sb.pushUpstreamRelease({ version: '0.3.1', marker: 'v0.3.1' });
      const t0 = 1_760_000_000_000;

      const first = await checkForUpdates(sb.devLeadHome, { nowMs: t0, env: notifyEnv });
      assert.equal(first.cached, false);
      assert.equal(first.status, 'update_available');
      assert.equal(first.behindCount, 1);
      assert.equal(first.remoteCommit, commit1);
      assert.equal(first.remoteVersion, '0.3.1');

      // Within 12h throttle returns cached result
      const commit2 = sb.pushUpstreamRelease({ version: '0.3.2', marker: 'v0.3.2' });
      const throttled = await checkForUpdates(sb.devLeadHome, { nowMs: t0 + 3600_000, env: notifyEnv });
      assert.equal(throttled.cached, true);
      assert.equal(throttled.remoteCommit, commit1);

      // force: true bypasses throttle
      const forced = await checkForUpdates(sb.devLeadHome, { force: true, nowMs: t0 + 3600_000, env: notifyEnv });
      assert.equal(forced.cached, false);
      assert.equal(forced.remoteCommit, commit2);
      assert.equal(forced.behindCount, 2);

      // Dirty worktree blocked
      writeFileSync(join(sb.localRepo, 'UNCOMMITTED.txt'), 'wip\n', 'utf-8');
      const dirtyCheck = await checkForUpdates(sb.devLeadHome, { force: true, nowMs: t0 + 7200_000, env: notifyEnv });
      assert.equal(dirtyCheck.status, 'skipped_dirty');
      const dirtyApply = await applyUpdate(sb.devLeadHome, { env: notifyEnv });
      assert.equal(dirtyApply.ok, false);
      assert.equal(dirtyApply.status, 'skipped_dirty');
      assert.equal(git(sb.localRepo, ['rev-parse', 'HEAD']), sb.initialCommit);
    } finally {
      sb.cleanup();
    }
  });

  test('applyUpdate triggers restart callback ONLY in supervised mode and NEVER self-exits in standalone mode', async () => {
    // 1. Standalone (unsupervised) mode: updates cleanly, NEVER triggers onBeforeRestart
    const sbStandalone = createSandbox({ initialVersion: '0.3.0' });
    try {
      const commitV4 = sbStandalone.pushUpstreamRelease({ version: '0.4.0', marker: 'standalone-v4' });
      let standaloneRestartCalled = false;
      const res = await applyUpdate(sbStandalone.devLeadHome, {
        env: sbStandalone.sandboxEnv(),
        restartDelayMs: 30,
        onBeforeRestart() { standaloneRestartCalled = true; },
      });
      assert.equal(res.ok, true);
      assert.equal(res.status, 'updated');
      assert.equal(res.toCommit, commitV4);
      assert.equal(res.supervised, false);
      assert.equal(res.restarting, false);
      assert.equal(res.manualRestartRequired, true);
      await new Promise((r) => setTimeout(r, 80));
      assert.equal(standaloneRestartCalled, false, 'Standalone mode must NEVER invoke restart/exit callback');
      assert.equal(JSON.parse(readFileSync(join(sbStandalone.pluginDst, 'plugin.json'), 'utf-8')).version, '0.4.0');
    } finally {
      sbStandalone.cleanup();
    }

    // 2. Supervised mode (Antigravity sidecar): schedules delayed onBeforeRestart cleanly
    const sbSup = createSandbox({ initialVersion: '0.3.0', installFlags: ['--all-clients'] });
    try {
      const commitV4 = sbSup.pushUpstreamRelease({ version: '0.4.0', marker: 'supervised-v4' });
      let restartPayload = null;
      let resolveRestart;
      const restartDone = new Promise((r) => { resolveRestart = r; });

      const res = await applyUpdate(sbSup.devLeadHome, {
        env: sbSup.sandboxEnv({ ANTIGRAVITY_LS_ADDRESS: '127.0.0.1:9999' }),
        restartDelayMs: 50,
        onBeforeRestart(payload) { restartPayload = payload; resolveRestart(); },
      });
      assert.equal(restartPayload, null, 'Callback must not fire synchronously');
      assert.equal(res.ok, true);
      assert.equal(res.supervised, true);
      assert.equal(res.restarting, true);
      assert.equal(res.manualRestartRequired, false);
      assert.equal(lstatSync(join(sbSup.fakeHome, '.codex', 'skills', 'dev-lead')).isSymbolicLink(), true);

      await restartDone;
      assert.equal(restartPayload.toCommit, commitV4);
    } finally {
      sbSup.cleanup();
    }
  });

  test('detects local drift, refuses diverged/non-default branches, and handles offline remotes safely', async () => {
    const sb = createSandbox({ initialVersion: '0.3.0' });
    try {
      const env = sb.sandboxEnv();

      // Local commit drift
      writeFileSync(join(sb.localRepo, 'plugins', 'dev-lead-panel', 'plugin.json'), JSON.stringify({ name: 'dev-lead-panel', version: '0.3.5' }) + '\n');
      git(sb.localRepo, ['add', '.']);
      gitCommit(sb.localRepo, 'feat: local 0.3.5');
      const chkDrift = await checkForUpdates(sb.devLeadHome, { force: true, env });
      assert.equal(chkDrift.status, 'drift_detected');
      assert.equal(chkDrift.driftDetected, true);

      const healed = await applyUpdate(sb.devLeadHome, { env });
      assert.equal(healed.ok, true);
      assert.equal(healed.status, 'synced_local');
      assert.equal(healed.restarting, false);
      assert.equal(healed.manualRestartRequired, true);

      // Diverged branch refused
      sb.pushUpstreamRelease({ version: '0.4.0', marker: 'remote-div' });
      const divRes = await applyUpdate(sb.devLeadHome, { env });
      assert.equal(divRes.ok, false);
      assert.equal(divRes.status, 'skipped_diverged');

      // Non-default branch refused unless overridden
      git(sb.localRepo, ['checkout', '-b', 'feat/custom']);
      assert.equal((await applyUpdate(sb.devLeadHome, { env })).status, 'skipped_branch');

      // Offline remote degrades cleanly
      git(sb.localRepo, ['checkout', 'main']);
      git(sb.localRepo, ['remote', 'set-url', 'origin', join(sb.root, 'missing.git')]);
      const offline = await checkForUpdates(sb.devLeadHome, { force: true, env });
      assert.equal(offline.status, 'offline');
    } finally {
      sb.cleanup();
    }
  });
});

describe('createAutoUpdateScheduler — notify, auto idle-gating, standalone anti-suicide & unref timers', () => {
  test(
    'notify mode emits onUpdateReady without applying; auto mode respects busy gate and supervisor flag',
    { skip: process.platform === 'win32' ? 'Unix bash install.sh/update.sh scripts run on POSIX' : false },
    async () => {
    const sb = createSandbox({ initialVersion: '0.3.0' });
    let scheduler = null;
    try {
      const commitV4 = sb.pushUpstreamRelease({ version: '0.4.0', marker: 'sched-v4' });
      const notified = [];
      let restartCount = 0;

      // 1. notify mode
      scheduler = createAutoUpdateScheduler({
        devLeadHome: sb.devLeadHome,
        env: sb.sandboxEnv({ DEV_LEAD_AUTO_UPDATE: 'notify' }),
        autoStart: false,
        onUpdateReady: (st) => notified.push(st),
        onRequestRestart: () => { restartCount += 1; },
      });
      await scheduler.checkNow({ force: true });
      scheduler.stop();
      assert.equal(notified.length, 1);
      assert.equal(notified[0].remoteCommit, commitV4);
      assert.equal(restartCount, 0);
      assert.equal(git(sb.localRepo, ['rev-parse', 'HEAD']), sb.initialCommit);

      // 2. auto mode in standalone (unsupervised) defers when busy, applies when idle, and NEVER triggers restart!
      let busy = true;
      let manualReady = null;
      let resolveReady;
      const readyPromise = new Promise((r) => { resolveReady = r; });

      scheduler = createAutoUpdateScheduler({
        devLeadHome: sb.devLeadHome,
        env: sb.sandboxEnv({ DEV_LEAD_AUTO_UPDATE: 'auto' }),
        supervised: false,
        busyRetryMs: 60,
        restartDelayMs: 30,
        autoStart: false,
        hasActiveUndoOrBusy: () => busy,
        onUpdateReady: (st) => {
          if (st.manualRestartRequired) { manualReady = st; resolveReady(); }
        },
        onRequestRestart: () => { restartCount += 1; },
      });
      const first = await scheduler.checkNow({ force: true });
      assert.equal(first.deferredBusy, true);
      assert.equal(git(sb.localRepo, ['rev-parse', 'HEAD']), sb.initialCommit);

      busy = false;
      const keepAlive = setTimeout(() => {}, 3000);
      try {
        await readyPromise;
      } finally {
        clearTimeout(keepAlive);
      }
      assert.ok(manualReady);
      assert.equal(manualReady.status, 'updated');
      assert.equal(manualReady.manualRestartRequired, true);
      assert.equal(restartCount, 0, 'Standalone auto-update MUST NOT self-kill');
      assert.equal(git(sb.localRepo, ['rev-parse', 'HEAD']), commitV4);
    } finally {
      scheduler?.stop();
      sb.cleanup();
    }
  });

  test('scheduler timers are unref()d and do not prevent Node process exit', () => {
    const bridgeUrl = new URL('../plugins/dev-lead-panel/sidecars/panel/lib/infra/updater-bridge.mjs', import.meta.url).href;
    const out = execFileSync(
      process.execPath,
      [
        '--input-type=module',
        '-e',
        `import { createAutoUpdateScheduler } from ${JSON.stringify(bridgeUrl)};
         createAutoUpdateScheduler({ devLeadHome: '', intervalMs: 600000, initialDelayMs: 600000 });
         console.log('exiting-cleanly');`,
      ],
      { encoding: 'utf-8', timeout: 3_000 },
    );
    assert.equal(out.trim(), 'exiting-cleanly');
  });
});
