/**
 * Infrastructure Layer — Multi-Harness Transport Registry (`HarnessTransport`).
 *
 * Unifies decision feedback delivery across Antigravity, Claude Code, OpenAI Codex,
 * and Cursor so the standalone Web panel can dispatch decisions seamlessly even
 * outside Antigravity Desktop:
 *   - antigravity : `agentapi send-message` (opt-in `DEV_LEAD_INBOX_FALLBACK=1` inbox fallback)
 *   - claude      : reliable `<lead>/inbox.jsonl` queue (opt-in `DEV_LEAD_CLAUDE_CLI_DISPATCH=1`)
 *   - codex       : reliable `<lead>/inbox.jsonl` queue (opt-in `DEV_LEAD_CODEX_CLI_DISPATCH=1`)
 *   - cursor      : direct reliable `<lead>/inbox.jsonl` queue
 *
 * Zero external dependencies — Node.js standard library ESM only.
 */

import { execFile } from 'node:child_process';
import { existsSync, statSync } from 'node:fs';
import { isValidInstanceName } from '../domain/parser.mjs';
import { execAgentApi, resolveProjectIdForConversation } from './agentapi.mjs';
import { VALID_HARNESSES, appendInboxMessage, normalizeHarness, resolveInboxPath } from './fs-store.mjs';

const CLI_DISPATCH_TIMEOUT_MS = 15_000;
const SAFE_SESSION_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$/;

export const SUPPORTED_HARNESSES = Object.freeze([...VALID_HARNESSES]);

function isTruthyEnv(raw) {
  if (typeof raw !== 'string') return false;
  const v = raw.trim().toLowerCase();
  return v === '1' || v === 'true';
}

function isSafeSessionId(id) {
  return typeof id === 'string' && !id.includes('..') && SAFE_SESSION_ID_RE.test(id);
}

function execCliCommand(bin, args, { env = process.env, cwd = '', timeoutMs = CLI_DISPATCH_TIMEOUT_MS } = {}) {
  return new Promise((resolve, reject) => {
    const execOpts = {
      encoding: 'utf-8',
      env,
      timeout: timeoutMs,
      maxBuffer: 2 * 1024 * 1024,
    };
    if (cwd && typeof cwd === 'string') {
      try {
        if (existsSync(cwd) && statSync(cwd).isDirectory()) {
          execOpts.cwd = cwd;
        }
      } catch {
        // Ignore unreadable cwd; inherit current working directory.
      }
    }

    execFile(bin, args, execOpts, (err, stdout, stderr) => {
      const trimmedOut = (stdout || '').trim();
      const trimmedErr = (stderr || '').trim();
      if (err) {
        reject(
          Object.assign(new Error(trimmedErr || err.message || `${bin} failed`), {
            code: typeof err.code === 'string' ? err.code : undefined,
            exitCode: typeof err.code === 'number' ? err.code : 1,
            stdout: trimmedOut,
            stderr: trimmedErr,
          }),
        );
        return;
      }
      resolve({
        stdout: trimmedOut,
        stderr: trimmedErr,
        exitCode: 0,
      });
    });
  });
}

function queueToInbox(ctx, { harness, projectId = null, fallback = false, fallbackReason = '' }) {
  const {
    devLeadHome = '',
    leadName = '',
    conversationId = '',
    message = '',
    decisionId = '',
    title = '',
    selectedOption = '',
    note = '',
    appendInboxFn = appendInboxMessage,
  } = ctx;

  if (!devLeadHome || !isValidInstanceName(leadName)) {
    throw Object.assign(new Error('Missing or invalid leadName for inbox delivery'), {
      statusCode: 400,
    });
  }

  const entry = appendInboxFn(devLeadHome, leadName, {
    decisionId,
    title,
    selectedOption,
    note,
    message,
    conversationId,
    harness,
    source: 'panel',
  });

  const result = {
    queued: true,
    inboxPath: resolveInboxPath(devLeadHome, leadName),
    entry,
  };
  if (fallback) {
    result.fallback = true;
    result.fallbackReason = fallbackReason || 'direct transport unavailable';
  }

  return {
    harness,
    delivery: 'inbox_queued',
    projectId: projectId || null,
    result,
  };
}

async function dispatchAntigravity(ctx) {
  const {
    devLeadHome = '',
    leadName = '',
    conversationId = '',
    message = '',
    title = '',
    asUser = true,
    model = '',
    projectId: requestedProjectId = '',
    env = process.env,
    execAgentApiFn = execAgentApi,
    resolveProjectIdFn = resolveProjectIdForConversation,
  } = ctx;

  const projectId =
    (typeof requestedProjectId === 'string' && requestedProjectId.trim()) ||
    (await resolveProjectIdFn(conversationId));

  const args = ['send-message'];
  if (asUser) {
    args.push('--as-user');
    if (model) args.push(`--model=${model}`);
  } else if (title) {
    args.push(`--title=${title}`);
  }
  args.push(conversationId, message);

  try {
    const result = await execAgentApiFn(args, { projectId });
    return {
      harness: 'antigravity',
      delivery: 'agentapi',
      projectId: projectId || null,
      result,
    };
  } catch (err) {
    if (isTruthyEnv(env.DEV_LEAD_INBOX_FALLBACK) && devLeadHome && isValidInstanceName(leadName)) {
      return queueToInbox(ctx, {
        harness: 'antigravity',
        projectId: projectId || null,
        fallback: true,
        fallbackReason: err.message || 'agentapi unavailable',
      });
    }
    throw err;
  }
}

async function dispatchClaude(ctx) {
  const {
    devLeadHome = '',
    leadName = '',
    conversationId = '',
    message = '',
    cwd = '',
    env = process.env,
    execCliFn = execCliCommand,
  } = ctx;

  if (isTruthyEnv(env.DEV_LEAD_CLAUDE_CLI_DISPATCH) && isSafeSessionId(conversationId)) {
    const bin = (env.DEV_LEAD_CLAUDE_BIN || 'claude').trim() || 'claude';
    try {
      const cliRes = await execCliFn(bin, ['--resume', conversationId, '-p', message], { env, cwd });
      return {
        harness: 'claude',
        delivery: 'cli_resume',
        projectId: null,
        result: {
          dispatched: true,
          command: bin,
          stdout: cliRes.stdout,
          stderr: cliRes.stderr,
        },
      };
    } catch (err) {
      if (devLeadHome && isValidInstanceName(leadName)) {
        return queueToInbox(ctx, {
          harness: 'claude',
          fallback: true,
          fallbackReason: err.message || 'claude cli dispatch failed',
        });
      }
      throw err;
    }
  }

  return queueToInbox(ctx, { harness: 'claude' });
}

async function dispatchCodex(ctx) {
  const {
    devLeadHome = '',
    leadName = '',
    conversationId = '',
    message = '',
    cwd = '',
    env = process.env,
    execCliFn = execCliCommand,
  } = ctx;

  if (isTruthyEnv(env.DEV_LEAD_CODEX_CLI_DISPATCH) && isSafeSessionId(conversationId)) {
    const bin = (env.DEV_LEAD_CODEX_BIN || 'codex').trim() || 'codex';
    try {
      const cliRes = await execCliFn(bin, ['exec', 'resume', conversationId, message], { env, cwd });
      return {
        harness: 'codex',
        delivery: 'cli_resume',
        projectId: null,
        result: {
          dispatched: true,
          command: bin,
          stdout: cliRes.stdout,
          stderr: cliRes.stderr,
        },
      };
    } catch (err) {
      if (devLeadHome && isValidInstanceName(leadName)) {
        return queueToInbox(ctx, {
          harness: 'codex',
          fallback: true,
          fallbackReason: err.message || 'codex cli dispatch failed',
        });
      }
      throw err;
    }
  }

  return queueToInbox(ctx, { harness: 'codex' });
}

async function dispatchCursor(ctx) {
  return queueToInbox(ctx, { harness: 'cursor' });
}

export const TRANSPORT_REGISTRY = Object.freeze({
  antigravity: Object.freeze({
    harness: 'antigravity',
    defaultDelivery: 'agentapi',
    dispatch: dispatchAntigravity,
  }),
  claude: Object.freeze({
    harness: 'claude',
    defaultDelivery: 'inbox_queued',
    dispatch: dispatchClaude,
  }),
  codex: Object.freeze({
    harness: 'codex',
    defaultDelivery: 'inbox_queued',
    dispatch: dispatchCodex,
  }),
  cursor: Object.freeze({
    harness: 'cursor',
    defaultDelivery: 'inbox_queued',
    dispatch: dispatchCursor,
  }),
});

/**
 * Resolve a harness name (`antigravity | claude | codex | cursor`) to its transport adapter.
 * Unknown or empty values safely default to `antigravity`.
 */
export function resolveTransport(harness) {
  const canonical = normalizeHarness(harness, 'antigravity');
  return TRANSPORT_REGISTRY[canonical];
}

/**
 * Dispatch a panel decision to the target instance's harness transport.
 *
 * @returns {Promise<{ harness: string, delivery: 'agentapi'|'inbox_queued'|'cli_resume', projectId: string|null, result: object }>}
 */
export async function dispatchDecision({
  devLeadHome = '',
  leadName = '',
  conversationId = '',
  harness = 'antigravity',
  message = '',
  decisionId = '',
  title = '',
  selectedOption = '',
  note = '',
  asUser = true,
  model = '',
  projectId = '',
  cwd = '',
  env = process.env,
  execAgentApiFn = execAgentApi,
  resolveProjectIdFn = resolveProjectIdForConversation,
  execCliFn = execCliCommand,
  appendInboxFn = appendInboxMessage,
} = {}) {
  const finalMessage = String(message || '').trim();
  if (!finalMessage) {
    throw Object.assign(new Error('Decision message must not be empty'), { statusCode: 400 });
  }

  const transport = resolveTransport(harness);
  return transport.dispatch({
    devLeadHome,
    leadName,
    conversationId,
    harness: transport.harness,
    message: finalMessage,
    decisionId,
    title,
    selectedOption,
    note,
    asUser,
    model,
    projectId,
    cwd,
    env,
    execAgentApiFn,
    resolveProjectIdFn,
    execCliFn,
    appendInboxFn,
  });
}
