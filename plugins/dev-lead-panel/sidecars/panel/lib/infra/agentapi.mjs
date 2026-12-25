/**
 * Infrastructure Layer — Antigravity Language Server `agentapi` CLI bridge.
 */

import { execFile } from 'node:child_process';

const AGENTAPI_TIMEOUT_MS = 15_000;

export function execAgentApi(args, { projectId } = {}) {
  return new Promise((resolve, reject) => {
    const exe = (process.env.ANTIGRAVITY_AGENTAPI_EXE || '').trim();
    const file = exe || 'agentapi';
    const execArgs = exe ? ['agentapi', ...args] : args;
    const env = { ...process.env, PYTHONUTF8: '1', PYTHONIOENCODING: 'utf-8' };
    if (projectId) {
      env.ANTIGRAVITY_PROJECT_ID = projectId;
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
      { encoding: 'utf-8', env, timeout: AGENTAPI_TIMEOUT_MS, maxBuffer: 2 * 1024 * 1024, windowsHide: true },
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

export async function resolveProjectIdForConversation(conversationId) {
  try {
    const meta = await execAgentApi(['get-conversation-metadata', conversationId]);
    const pid = meta?.response?.conversationMetadata?.metadata?.projectId;
    return typeof pid === 'string' && pid ? pid : undefined;
  } catch {
    return undefined;
  }
}
