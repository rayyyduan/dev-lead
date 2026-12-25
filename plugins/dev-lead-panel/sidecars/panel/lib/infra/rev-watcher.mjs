/**
 * Infrastructure Layer — Single-file revision watcher (`.rev` + `preferences.md` + `local.md`).
 *
 * Replaces the legacy 20-item recursive blacklist directory watcher. Watches ONLY
 * `<devLeadHome>` root (non-recursive) for atomic `.rev` / `preferences.md` / `local.md` updates
 * paired with a lightweight low-frequency `unref()`d fallback poll. Any unrelated
 * file write (SQLite WAL/SHM, `.panel-url`, `.lock`, etc.) produces zero echo.
 *
 * Zero external dependencies — Node.js standard library ESM only.
 */

import { existsSync, mkdirSync, readFileSync, statSync, watch } from 'node:fs';
import { join } from 'node:path';

const DEFAULT_DEBOUNCE_MS = 80;
const DEFAULT_POLL_INTERVAL_MS = 2_000;

function readRevValue(revPath) {
  try {
    if (!existsSync(revPath)) return '';
    return readFileSync(revPath, 'utf-8').trim();
  } catch {
    return '';
  }
}

function readMtimeMs(filePath) {
  try {
    if (!existsSync(filePath)) return 0;
    return statSync(filePath).mtimeMs || 0;
  } catch {
    return 0;
  }
}

export function createRevWatcher(
  devLeadHome,
  onChange,
  { debounceMs = DEFAULT_DEBOUNCE_MS, pollIntervalMs = DEFAULT_POLL_INTERVAL_MS } = {},
) {
  const revPath = join(devLeadHome, '.rev');
  const prefsPath = join(devLeadHome, 'preferences.md');
  const localPath = join(devLeadHome, 'local.md');

  let closed = false;
  let rootWatcher = null;
  let debounceTimer = null;
  let pollTimer = null;
  let pendingReason = null;

  let lastRev = readRevValue(revPath);
  let lastPrefsMtimeMs = readMtimeMs(prefsPath);
  let lastLocalMtimeMs = readMtimeMs(localPath);

  function scheduleEmit(reason) {
    if (closed) return;
    pendingReason = pendingReason === 'rev' ? 'rev' : reason;
    if (debounceTimer) clearTimeout(debounceTimer);
    debounceTimer = setTimeout(() => {
      debounceTimer = null;
      const emitReason = pendingReason || 'rev';
      pendingReason = null;
      if (!closed && typeof onChange === 'function') {
        onChange({ rev: lastRev, reason: emitReason });
      }
    }, Math.max(0, debounceMs));
    debounceTimer.unref?.();
  }

  function checkNow() {
    if (closed) return false;
    const nextRev = readRevValue(revPath);
    const nextPrefs = readMtimeMs(prefsPath);
    const nextLocal = readMtimeMs(localPath);

    let changedReason = null;
    if (nextRev !== lastRev) {
      lastRev = nextRev;
      changedReason = 'rev';
    }
    if (nextPrefs !== lastPrefsMtimeMs) {
      lastPrefsMtimeMs = nextPrefs;
      if (!changedReason) changedReason = 'preferences';
    }
    if (nextLocal !== lastLocalMtimeMs) {
      lastLocalMtimeMs = nextLocal;
      if (!changedReason) changedReason = 'local';
    }

    if (changedReason) {
      scheduleEmit(changedReason);
      return true;
    }
    return false;
  }

  function attachWatcher() {
    if (closed || rootWatcher) return;
    try {
      mkdirSync(devLeadHome, { recursive: true });
      rootWatcher = watch(devLeadHome, { persistent: false }, (_eventType, filename) => {
        if (closed) return;
        const name = typeof filename === 'string' ? filename : '';
        // Atomic os.replace() emits rename events for `.rev` / `.rev.*.tmp` / `preferences.md` / `local.md` (or null).
        if (!name || name === '.rev' || name === 'preferences.md' || name === 'local.md' || name.startsWith('.rev.')) {
          checkNow();
        }
      });
      rootWatcher.on('error', () => {
        try {
          rootWatcher?.close();
        } catch {
          // Ignore close error.
        }
        rootWatcher = null;
      });
    } catch {
      rootWatcher = null;
    }
  }

  attachWatcher();

  if (Number.isFinite(pollIntervalMs) && pollIntervalMs > 0) {
    pollTimer = setInterval(() => {
      if (!rootWatcher && existsSync(devLeadHome)) {
        attachWatcher();
      }
      checkNow();
    }, pollIntervalMs);
    pollTimer.unref?.();
  }

  return {
    getRev() {
      return lastRev;
    },
    refresh() {
      if (!rootWatcher && !closed) attachWatcher();
      return checkNow();
    },
    close() {
      if (closed) return;
      closed = true;
      if (debounceTimer) {
        clearTimeout(debounceTimer);
        debounceTimer = null;
      }
      if (pollTimer) {
        clearInterval(pollTimer);
        pollTimer = null;
      }
      if (rootWatcher) {
        try {
          rootWatcher.close();
        } catch {
          // Ignore already-closed watcher.
        }
        rootWatcher = null;
      }
    },
  };
}
