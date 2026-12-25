/**
 * HTTP Layer — Update status and apply route handlers over `updater-bridge.mjs`.
 */

import { existsSync } from 'node:fs';
import {
  applyUpdate,
  checkForUpdates,
  createEmptyUpdateState,
  readInstallMeta,
} from '../infra/updater-bridge.mjs';
import { readJsonBody, sendJson } from './security.mjs';

const UPDATE_CONFLICT_STATUSES = new Set([
  'in_progress',
  'skipped_dirty',
  'skipped_diverged',
  'skipped_branch',
  'skipped_not_git',
  'skipped_no_remote',
  'skipped_no_meta',
]);

export function formatUpdateFailureReason(result) {
  switch (result?.status || 'error') {
    case 'in_progress':
      return '已有更新任务正在执行中，请稍候再试';
    case 'skipped_dirty':
      return '工作区有未提交改动，已中止更新，请先提交或暂存本地修改';
    case 'skipped_diverged':
      return '本地分支与远程存在分叉，无法安全 fast-forward，请手动同步仓库';
    case 'skipped_branch':
      return `当前分支（${result?.branch || 'detached HEAD'}）非受控主分支，已安全跳过自动更新`;
    case 'skipped_not_git':
      return '安装来源目录不存在或不是有效的 Git 仓库，无法自动更新';
    case 'skipped_no_remote':
      return '仓库未配置 origin 远程地址，无法拉取远程更新';
    case 'skipped_no_meta':
      return '未找到安装元信息（.install-meta.json），请先运行 install.sh 完成安装';
    case 'offline':
      return '无法连接远程仓库，请检查网络后重试';
    default:
      return result?.error ? `更新失败：${result.error}` : '更新执行失败，请稍后重试';
  }
}

export function createUpdateHandlers({ devLeadHome, getUpdateMode, onBeforeRestart, restartDelayMs, supervised }) {
  async function handleUpdateStatus(_req, res, url) {
    const forceParam = (url.searchParams.get('force') || '').trim().toLowerCase();
    const force = forceParam === '1' || forceParam === 'true';
    const mode = getUpdateMode();
    if (mode === 'off') {
      sendJson(res, 200, { ok: true, ...createEmptyUpdateState(), mode: 'off', skipped: true, cached: false, status: 'off' });
      return;
    }
    const meta = readInstallMeta(devLeadHome);
    if (!meta || !meta.repoDir) {
      sendJson(res, 200, { ok: true, ...createEmptyUpdateState(), mode, skipped: true, cached: false, status: 'skipped_no_meta', error: '' });
      return;
    }
    if (!existsSync(meta.repoDir)) {
      sendJson(res, 200, {
        ok: true,
        ...createEmptyUpdateState(),
        mode,
        skipped: true,
        cached: false,
        installedVersion: meta.installedVersion,
        installedCommit: meta.installedCommit,
        status: 'skipped_not_git',
        error: 'Repository directory not found',
      });
      return;
    }
    sendJson(res, 200, { ok: true, ...(await checkForUpdates(devLeadHome, { force })) });
  }

  async function handleUpdateApply(req, res) {
    const body = await readJsonBody(req);
    const meta = readInstallMeta(devLeadHome);
    if (!meta || !meta.repoDir) {
      sendJson(res, 409, {
        ok: false,
        status: 'skipped_no_meta',
        restartRecommended: false,
        restarting: false,
        error: formatUpdateFailureReason({ status: 'skipped_no_meta' }),
        detail: 'Missing .install-meta.json',
      });
      return;
    }
    if (!existsSync(meta.repoDir)) {
      sendJson(res, 409, {
        ok: false,
        status: 'skipped_not_git',
        restartRecommended: false,
        restarting: false,
        error: formatUpdateFailureReason({ status: 'skipped_not_git' }),
        detail: 'Repository directory not found',
      });
      return;
    }

    const applyOpts = { forceSync: body.forceSync === true, onBeforeRestart, supervised };
    if (typeof restartDelayMs === 'number' && Number.isFinite(restartDelayMs) && restartDelayMs >= 0) {
      applyOpts.restartDelayMs = restartDelayMs;
    }
    const result = await applyUpdate(devLeadHome, applyOpts);
    if (result.ok) {
      sendJson(res, 200, result);
      return;
    }
    const httpStatus = UPDATE_CONFLICT_STATUSES.has(result.status) ? 409 : 500;
    sendJson(res, httpStatus, {
      ...result,
      ok: false,
      error: formatUpdateFailureReason(result),
      detail: result.error || '',
    });
  }

  return { handleUpdateStatus, handleUpdateApply };
}
