/**
 * Infrastructure Layer — Debounced directory watcher with proper non-recursive
 * fallback (watches instance dirs & reports/, refreshes on new dirs, prunes deleted dirs).
 */

import { existsSync, readdirSync, watch } from 'node:fs';
import { basename, join } from 'node:path';

const IGNORED_NAMES = new Set([
  '.panel-url',
  '.snooze.json',
  '.pending-ack.json',
  '.install-meta.json',
  '.update-check.json',
  'registry.json',
  'events.jsonl',
  'inbox.jsonl',
  '.lock',
  '.DS_Store',
]);

const IGNORED_PREFIXES = [
  '.panel-url.',
  '.snooze.json.',
  '.pending-ack.json.',
  '.install-meta.json.',
  '.update-check.json.',
  'registry.json.',
  '.registry.json.',
  'events.jsonl.',
  'inbox.jsonl.',
  '.inbox.jsonl.',
];

function shouldIgnoreFilename(filename) {
  if (!filename) return false;
  const raw = String(filename);
  const base = basename(raw);
  if (IGNORED_NAMES.has(base)) return true;
  if (base.endsWith('.tmp')) return true;
  if (IGNORED_PREFIXES.some((prefix) => base.startsWith(prefix))) {
    return true;
  }
  return false;
}

export function createDirectoryWatcher(devLeadHome, onChange, { debounceMs = 200, forceNonRecursive = false } = {}) {
  const watchers = new Map();
  let debounceTimer = null;
  let isRecursive = false;
  let closed = false;

  function scheduleEmit(filename) {
    if (closed) return;
    if (shouldIgnoreFilename(filename)) return;
    if (debounceTimer) clearTimeout(debounceTimer);
    debounceTimer = setTimeout(() => {
      debounceTimer = null;
      if (!closed) onChange('fs');
    }, debounceMs);
  }

  function closeWatcherKey(key) {
    const existing = watchers.get(key);
    if (!existing) return;
    watchers.delete(key);
    try {
      existing.close();
    } catch {
      // Ignore close errors.
    }
  }

  function attachSingleDir(dirPath, onDirEvent) {
    if (watchers.has(dirPath) || !existsSync(dirPath)) return;
    try {
      const w = watch(dirPath, (_event, filename) => {
        onDirEvent(filename);
      });
      w.on('error', () => {
        closeWatcherKey(dirPath);
      });
      watchers.set(dirPath, w);
    } catch {
      // Ignore unwatched directory.
    }
  }

  function syncSubdirWatchers() {
    if (closed || isRecursive || !existsSync(devLeadHome)) return;

    const desiredDirs = new Set();
    try {
      for (const entry of readdirSync(devLeadHome, { withFileTypes: true })) {
        if (!entry.isDirectory() || entry.name.startsWith('.')) continue;
        const instDir = join(devLeadHome, entry.name);
        desiredDirs.add(instDir);
        const reportsDir = join(instDir, 'reports');
        if (existsSync(reportsDir)) {
          desiredDirs.add(reportsDir);
        }
      }
    } catch {
      return;
    }

    // Prune watchers for deleted directories
    for (const key of [...watchers.keys()]) {
      if (key === '__root__') continue;
      if (!desiredDirs.has(key)) {
        closeWatcherKey(key);
      }
    }

    // Attach watchers for newly discovered instance & reports directories
    for (const dirPath of desiredDirs) {
      if (watchers.has(dirPath)) continue;
      attachSingleDir(dirPath, (filename) => {
        // Re-scan if reports/ subdir might have just been created inside an instance dir
        if (!dirPath.endsWith(`${join('', 'reports')}`)) {
          syncSubdirWatchers();
        }
        scheduleEmit(filename);
      });
    }
  }

  function attachWatchers() {
    if (closed || !existsSync(devLeadHome)) return;

    if (!watchers.has('__root__')) {
      if (!forceNonRecursive) {
        try {
          const rootWatcher = watch(devLeadHome, { recursive: true }, (_event, filename) => {
            scheduleEmit(filename);
          });
          rootWatcher.on('error', () => {
            closeWatcherKey('__root__');
            isRecursive = false;
          });
          watchers.set('__root__', rootWatcher);
          isRecursive = true;
          return;
        } catch {
          isRecursive = false;
        }
      }

      try {
        const rootWatcher = watch(devLeadHome, (_event, filename) => {
          syncSubdirWatchers();
          scheduleEmit(filename);
        });
        rootWatcher.on('error', () => {
          closeWatcherKey('__root__');
        });
        watchers.set('__root__', rootWatcher);
        isRecursive = false;
      } catch {
        return;
      }
    }

    if (!isRecursive) {
      syncSubdirWatchers();
    }
  }

  attachWatchers();

  return {
    get isRecursive() {
      return isRecursive;
    },
    get watchedCount() {
      return watchers.size;
    },
    refresh: attachWatchers,
    close() {
      closed = true;
      if (debounceTimer) {
        clearTimeout(debounceTimer);
        debounceTimer = null;
      }
      for (const key of [...watchers.keys()]) {
        closeWatcherKey(key);
      }
    },
  };
}
