/**
 * Infrastructure Layer — Incremental `transcript.jsonl` tail & turn-completion detector.
 *
 * Tracks raw byte offsets with Buffer-level `\n` framing (never splitting multi-byte
 * UTF-8 characters across partial writes), filters out intermediate tool-call turns,
 * and coordinates with `ConversationService/GetConversation` (`RUN_STATE_IDLE`) to
 * extract the final user-facing `PLANNER_RESPONSE` markdown for a single turn.
 */

import { closeSync, existsSync, openSync, readSync, statSync } from 'node:fs';
import { join } from 'node:path';
import { getConversationState } from './conversation-service.mjs';
import { getAppDataDirs } from './runtime-utils.mjs';

const DEFAULT_TIMEOUT_MS = 120_000;
const DEFAULT_POLL_INTERVAL_MS = 400;
const DEFAULT_SETTLE_MS = 1_200;
const DEFAULT_IDLE_GRACE_MS = 1_500;
const DEFAULT_MAX_CONV_ERRORS = 3;
const RUNNING_STATES = new Set(['RUN_STATE_RUNNING', 'RUN_STATE_CANCELLING']);
const INCOMPLETE_STATUSES = new Set(['RUNNING', 'PENDING', 'IN_PROGRESS', 'STREAMING']);

export function resolveTranscriptPath(conversationId, { appDataDirs } = {}) {
  const cleanId = String(conversationId || '').trim();
  if (!cleanId) return '';
  const dirs = Array.isArray(appDataDirs) ? appDataDirs.filter(Boolean) : getAppDataDirs();
  let primary = '';
  for (const dir of dirs) {
    const candidate = join(dir, 'brain', cleanId, '.system_generated', 'logs', 'transcript.jsonl');
    if (!primary) primary = candidate;
    if (existsSync(candidate)) return candidate;
  }
  return primary;
}

export function getTranscriptOffset(filePath) {
  if (!filePath || !existsSync(filePath)) return 0;
  try {
    return Math.max(0, statSync(filePath).size);
  } catch {
    return 0;
  }
}

export function createIncrementalJsonlReader(filePath, initialOffset = 0) {
  let byteOffset = Math.max(0, Number(initialOffset) || 0);
  let pendingBuf = Buffer.alloc(0);

  function readNewEntries() {
    if (!filePath || !existsSync(filePath)) return [];
    let size = 0;
    try {
      size = statSync(filePath).size;
    } catch {
      return [];
    }
    if (size < byteOffset) {
      // File was rotated or truncated; restart from byte 0.
      byteOffset = 0;
      pendingBuf = Buffer.alloc(0);
    }
    const delta = size - byteOffset;
    if (delta <= 0) return [];

    const chunk = Buffer.allocUnsafe(delta);
    let fd = -1;
    let bytesRead = 0;
    try {
      fd = openSync(filePath, 'r');
      bytesRead = readSync(fd, chunk, 0, delta, byteOffset);
    } catch {
      return [];
    } finally {
      if (fd >= 0) {
        try { closeSync(fd); } catch { /* ignore */ }
      }
    }
    if (bytesRead <= 0) return [];
    byteOffset += bytesRead;

    const combined = pendingBuf.length > 0
      ? Buffer.concat([pendingBuf, chunk.subarray(0, bytesRead)])
      : chunk.subarray(0, bytesRead);

    const entries = [];
    let lineStart = 0;
    for (let i = 0; i < combined.length; i += 1) {
      if (combined[i] !== 0x0a) continue;
      const line = combined.subarray(lineStart, i).toString('utf-8').trim();
      lineStart = i + 1;
      if (!line) continue;
      try {
        const parsed = JSON.parse(line);
        if (parsed && typeof parsed === 'object') entries.push(parsed);
      } catch {
        // Ignore corrupted JSONL record without halting tailing.
      }
    }
    pendingBuf = lineStart < combined.length
      ? Buffer.from(combined.subarray(lineStart))
      : Buffer.alloc(0);
    return entries;
  }

  return {
    readNewEntries,
    getOffset: () => byteOffset,
  };
}

function classifyEntry(entry, state, nowMs) {
  state.sawNewEntry = true;
  state.lastEventAtMs = nowMs;
  const type = String(entry.type || '').trim();
  if (type === 'USER_INPUT') {
    // Anchor on the newly injected turn; discard any earlier in-flight turn replies.
    state.sawUserInput = true;
    state.lastReply = '';
    state.lastFallbackReply = '';
    state.lastReplyAtMs = 0;
    state.inToolCycle = false;
    state.idleSinceMs = 0;
    return;
  }
  if (type === 'GENERIC') {
    if (state.sawUserInput) state.inToolCycle = true;
    return;
  }
  if (type !== 'PLANNER_RESPONSE') return;

  const status = String(entry.status || '').trim().toUpperCase();
  const hasToolCalls = Array.isArray(entry.tool_calls) && entry.tool_calls.length > 0;
  const content = typeof entry.content === 'string' ? entry.content : '';
  const hasContent = content.trim().length > 0;

  if (!state.sawUserInput) {
    // Hold pre-USER_INPUT replies only as a fallback when no USER_INPUT entry ever arrives.
    if (!hasToolCalls && hasContent && (!status || !INCOMPLETE_STATUSES.has(status))) {
      state.preInputReply = content;
      state.preInputEventAtMs = nowMs;
    }
    return;
  }

  if (hasToolCalls) {
    state.inToolCycle = true;
    if (hasContent) state.lastFallbackReply = content;
    return;
  }
  if (status && INCOMPLETE_STATUSES.has(status)) {
    if (hasContent) state.lastFallbackReply = content;
    return;
  }
  if (hasContent) {
    state.lastReply = content;
    state.lastReplyAtMs = nowMs;
    state.inToolCycle = false;
  }
}

function delay(ms, signal) {
  return new Promise((resolve) => {
    if (signal?.aborted) {
      resolve();
      return;
    }
    const timer = setTimeout(() => {
      if (signal) signal.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    function onAbort() {
      clearTimeout(timer);
      resolve();
    }
    if (signal) signal.addEventListener('abort', onAbort, { once: true });
  });
}

export async function waitForTranscriptReply({
  transcriptPath,
  conversationId,
  startOffset = 0,
  getConversationFn = getConversationState,
  timeoutMs = DEFAULT_TIMEOUT_MS,
  pollIntervalMs = DEFAULT_POLL_INTERVAL_MS,
  settleMs = DEFAULT_SETTLE_MS,
  idleGraceMs = DEFAULT_IDLE_GRACE_MS,
  userInputGraceMs,
  maxConvErrorsBeforeFallback = DEFAULT_MAX_CONV_ERRORS,
  signal,
  nowFn = () => Date.now(),
} = {}) {
  const effTimeout = Math.max(50, Number(timeoutMs) || DEFAULT_TIMEOUT_MS);
  const effPoll = Math.max(20, Number(pollIntervalMs) || DEFAULT_POLL_INTERVAL_MS);
  const effSettle = Math.max(50, Number(settleMs) || DEFAULT_SETTLE_MS);
  const effIdleGrace = Math.max(50, Number(idleGraceMs) || DEFAULT_IDLE_GRACE_MS);
  const effUserInputGrace =
    userInputGraceMs !== undefined
      ? Math.max(50, Number(userInputGraceMs))
      : Math.min(Math.max(effSettle * 2, effIdleGrace), Math.max(50, Math.floor(effTimeout * 0.6)));
  const effMaxConvErrors = Math.max(1, Number(maxConvErrorsBeforeFallback) || DEFAULT_MAX_CONV_ERRORS);

  const startedAtMs = nowFn();
  const deadline = startedAtMs + effTimeout;
  const reader = createIncrementalJsonlReader(transcriptPath, startOffset);
  const state = {
    sawNewEntry: false,
    sawUserInput: false,
    sawRunning: false,
    inToolCycle: false,
    lastEventAtMs: 0,
    lastReplyAtMs: 0,
    idleSinceMs: 0,
    preInputEventAtMs: 0,
    consecutiveConvErrors: 0,
    lastReply: '',
    lastFallbackReply: '',
    preInputReply: '',
  };

  const drain = () => {
    const now = nowFn();
    for (const entry of reader.readNewEntries()) {
      classifyEntry(entry, state, now);
    }
  };

  while (!signal?.aborted) {
    drain();

    let conv = { ok: false, available: false, runState: '' };
    if (typeof getConversationFn === 'function' && conversationId) {
      try {
        conv = (await getConversationFn(conversationId, { signal })) || conv;
      } catch {
        conv = { ok: false, available: true, runState: '' };
      }
    }
    if (signal?.aborted) break;

    // Drain once more after async GetConversation call in case the final line flushed concurrently.
    drain();
    const afterNow = nowFn();

    if (conv.ok && conv.runState) {
      state.consecutiveConvErrors = 0;
      if (RUNNING_STATES.has(conv.runState)) {
        state.sawRunning = true;
        state.idleSinceMs = 0;
      } else if (conv.runState === 'RUN_STATE_IDLE') {
        if (state.sawUserInput && state.lastReply && !state.inToolCycle) {
          return { ok: true, reply: state.lastReply, reason: 'idle_with_reply', offset: reader.getOffset() };
        }
        if (state.sawUserInput && state.sawRunning) {
          if (!state.idleSinceMs) state.idleSinceMs = afterNow;
          if (afterNow - state.idleSinceMs >= effIdleGrace) {
            drain();
            if (state.lastReply && !state.inToolCycle) {
              return { ok: true, reply: state.lastReply, reason: 'idle_with_reply', offset: reader.getOffset() };
            }
            return {
              ok: false,
              reply: state.lastFallbackReply || '',
              reason: 'idle_without_reply',
              offset: reader.getOffset(),
            };
          }
        } else if (!state.sawUserInput && state.preInputReply) {
          // Wait for a grace window in case a prior desktop turn just finished and our USER_INPUT is about to land.
          if (!state.idleSinceMs) state.idleSinceMs = afterNow;
          if (afterNow - state.idleSinceMs >= effUserInputGrace) {
            drain();
            if (state.sawUserInput && state.lastReply && !state.inToolCycle) {
              return { ok: true, reply: state.lastReply, reason: 'idle_with_reply', offset: reader.getOffset() };
            }
            if (!state.sawUserInput && state.preInputReply) {
              return {
                ok: true,
                reply: state.preInputReply,
                reason: 'idle_without_user_input_fallback',
                offset: reader.getOffset(),
              };
            }
          }
        }
      }
    } else {
      if (conv.available) {
        state.consecutiveConvErrors += 1;
      }
      const canDegrade = !conv.available || state.consecutiveConvErrors >= effMaxConvErrors;
      if (canDegrade) {
        const degradeReason = !conv.available ? 'transcript_settled' : 'service_error_settled';
        if (
          state.sawUserInput &&
          state.lastReply &&
          !state.inToolCycle &&
          state.lastEventAtMs > 0 &&
          afterNow - state.lastEventAtMs >= effSettle
        ) {
          drain();
          if (state.sawUserInput && state.lastReply && !state.inToolCycle) {
            return { ok: true, reply: state.lastReply, reason: degradeReason, offset: reader.getOffset() };
          }
        } else if (
          !state.sawUserInput &&
          state.preInputReply &&
          state.preInputEventAtMs > 0 &&
          afterNow - state.preInputEventAtMs >= effUserInputGrace
        ) {
          drain();
          if (state.sawUserInput && state.lastReply && !state.inToolCycle) {
            return { ok: true, reply: state.lastReply, reason: degradeReason, offset: reader.getOffset() };
          }
          if (!state.sawUserInput && state.preInputReply) {
            return {
              ok: true,
              reply: state.preInputReply,
              reason: `${degradeReason}_without_user_input`,
              offset: reader.getOffset(),
            };
          }
        }
      }
    }

    if (afterNow >= deadline) break;
    const waitMs = Math.min(effPoll, Math.max(10, deadline - afterNow));
    await delay(waitMs, signal);
  }

  if (signal?.aborted) {
    return {
      ok: false,
      aborted: true,
      reply: state.lastReply || '',
      reason: 'aborted',
      offset: reader.getOffset(),
    };
  }

  drain();
  if (state.sawUserInput && state.lastReply && !state.inToolCycle) {
    return { ok: true, reply: state.lastReply, reason: 'timeout_with_reply', offset: reader.getOffset() };
  }
  return {
    ok: false,
    timedOut: true,
    reply: state.lastReply || state.lastFallbackReply || (!state.sawUserInput ? state.preInputReply : '') || '',
    reason: 'timeout',
    offset: reader.getOffset(),
  };
}
