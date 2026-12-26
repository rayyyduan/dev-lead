/**
 * Infrastructure Layer — Antigravity Language Server `agentapi` CLI bridge.
 */

import { execFile } from 'node:child_process';

const AGENTAPI_TIMEOUT_MS = 15_000;

export function execAgentApi(args, { projectId, env: baseEnv, timeoutMs } = {}) {
  return new Promise((resolve, reject) => {
    const sourceEnv = baseEnv || process.env;
    const exe = (sourceEnv.ANTIGRAVITY_AGENTAPI_EXE || '').trim();
    const file = exe || 'agentapi';
    const execArgs = exe ? ['agentapi', ...args] : args;
    const env = { ...sourceEnv, PYTHONUTF8: '1', PYTHONIOENCODING: 'utf-8' };
    if (projectId === null) {
      // Explicit null clears inherited workspace project ID for project-less sessions.
      delete env.ANTIGRAVITY_PROJECT_ID;
    } else if (typeof projectId === 'string') {
      const cleanProjectId = projectId.trim();
      if (cleanProjectId) {
        env.ANTIGRAVITY_PROJECT_ID = cleanProjectId;
      } else {
        // Explicit empty string clears inherited workspace project ID (e.g. meta lead).
        delete env.ANTIGRAVITY_PROJECT_ID;
      }
    }
    let targetFile = file;
    let targetArgs = execArgs;
    if (process.platform === 'win32' && /\.(?:cmd|bat)$/i.test(file)) {
      targetFile = env.ComSpec || env.COMSPEC || 'cmd.exe';
      targetArgs = ['/d', '/c', file, ...execArgs];
    }

    execFile(
      targetFile,
      targetArgs,
      {
        encoding: 'utf-8',
        env,
        timeout: Math.max(500, Number(timeoutMs) || AGENTAPI_TIMEOUT_MS),
        maxBuffer: 2 * 1024 * 1024,
        windowsHide: true,
      },
      (err, stdout, stderr) => {
        const trimmedOut = (stdout || '').trim();
        const trimmedErr = (stderr || '').trim();
        let parsed = null;
        if (trimmedOut) {
          try {
            parsed = JSON.parse(trimmedOut);
          } catch {
            parsed = null;
          }
        }
        if (err) {
          reject(
            Object.assign(new Error((parsed && parsed.error) || trimmedErr || err.message || 'agentapi failed'), {
              code: typeof err.code === 'string' ? err.code : undefined,
              exitCode: typeof err.code === 'number' ? err.code : 1,
              stdout: trimmedOut,
              stderr: trimmedErr,
              parsed,
            }),
          );
          return;
        }
        if (parsed && parsed.error) {
          reject(
            Object.assign(new Error(String(parsed.error)), {
              exitCode: 1,
              stdout: trimmedOut,
              stderr: trimmedErr,
              parsed,
            }),
          );
          return;
        }
        resolve(parsed ?? { raw: trimmedOut });
      },
    );
  });
}

export async function resolveProjectIdForConversation(
  conversationId,
  { execAgentApiFn = execAgentApi, env } = {},
) {
  try {
    const meta = await execAgentApiFn(['get-conversation-metadata', conversationId], { env });
    const pid = meta?.response?.conversationMetadata?.metadata?.projectId;
    return typeof pid === 'string' ? pid.trim() : undefined;
  } catch {
    return undefined;
  }
}

export async function sendMessageAsUser(
  conversationId,
  text,
  {
    projectId,
    fallbackProjectId,
    model = '',
    execAgentApiFn = execAgentApi,
    resolveProjectIdFn = resolveProjectIdForConversation,
    env,
  } = {},
) {
  let resolvedProjectId;
  if (projectId === null) {
    resolvedProjectId = null;
  } else if (typeof projectId === 'string') {
    resolvedProjectId = projectId.trim();
  } else {
    const lookedUp = await resolveProjectIdFn(conversationId, { execAgentApiFn, env });
    resolvedProjectId = lookedUp !== undefined ? lookedUp : fallbackProjectId;
  }
  const args = ['send-message', '--as-user'];
  if (typeof model === 'string' && model.trim()) {
    args.push(`--model=${model.trim()}`);
  }
  args.push(conversationId, text);
  const result = await execAgentApiFn(args, { projectId: resolvedProjectId, env });
  return { projectId: typeof resolvedProjectId === 'string' ? resolvedProjectId : '', args, result };
}
