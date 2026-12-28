/**
 * Frontend Pure Presentation Layer — Time, badge, audit-log, and update formatters.
 * Re-exports `escHtml`, `renderSafeInline`, `renderSafeMarkdown` from `./markdown.js`.
 * Zero DOM or browser global dependencies; directly unit-testable in Node.
 */

export { escHtml, renderSafeInline, renderSafeMarkdown } from './markdown.js';

export function stripMarkdownInline(text) {
  let s = String(text ?? '').replace(/\r\n?/g, '\n').trim();
  if (!s) return '';
  for (let i = 0; i < 4; i += 1) {
    const next = s.replace(/^(?:#{1,6}\s+|>\s*|[-*•▸►]\s+|\d+[.)、]\s+|\[[ xX]\]\s+)/, '').trim();
    if (next === s) break;
    s = next;
  }
  return s
    .replace(/!\[([^\]]*)\]\([^)]+\)/g, '$1')
    .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
    .replace(/\*\*([^*]+)\*\*/g, '$1')
    .replace(/(?<![A-Za-z0-9_])__([^_]+)__(?![A-Za-z0-9_])/g, '$1')
    .replace(/~~([^~]+)~~/g, '$1')
    .replace(/`([^`]+)`/g, '$1')
    .replace(/(?<!\*)\*([^\s*](?:[^*]*?[^\s*])?)\*(?!\*)/g, '$1')
    .replace(/\*\*/g, '')
    .replace(/`/g, '')
    .replace(/\s+/g, ' ')
    .trim();
}

export function formatWait(sinceMs, nowMs = Date.now(), { verbose = false } = {}) {
  const diffMs = Math.max(0, nowMs - (sinceMs || nowMs));
  const totalMin = Math.floor(diffMs / 60_000);
  const isOverdue = totalMin >= 30;
  const isUrgent = totalMin >= 120;

  let label = '';
  if (totalMin < 1) {
    label = '刚刚';
  } else if (totalMin < 60) {
    label = `${totalMin}min`;
  } else if (totalMin < 24 * 60) {
    const h = Math.floor(totalMin / 60);
    const m = totalMin % 60;
    const core = m > 0 ? `${h}h${m}m` : `${h}h`;
    label = verbose && isUrgent ? `已等待 ${core}` : core;
  } else {
    const d = Math.floor(totalMin / (24 * 60));
    const h = Math.floor((totalMin % (24 * 60)) / 60);
    const core = h > 0 ? `${d}d${h}h` : `${d}d`;
    label = verbose ? `已等待 ${core}` : core;
  }
  return { label, isOverdue, isUrgent };
}

export function formatClock(ms, nowMs = Date.now()) {
  const d = new Date(ms);
  const now = new Date(nowMs);
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');
  const sameDay =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate();
  if (sameDay) return `${hh}:${mm}`;
  return `明天 ${hh}:${mm}`;
}

export function formatRelativeTime(ms, nowMs = Date.now()) {
  if (typeof ms !== 'number' || !Number.isFinite(ms)) return '';
  const diffMs = Math.max(0, nowMs - ms);
  const totalMin = Math.floor(diffMs / 60_000);
  if (totalMin < 1) return '刚刚';
  if (totalMin < 60) return `${totalMin}min 前`;
  const totalHours = Math.floor(totalMin / 60);
  if (totalHours < 24) return `${totalHours}h 前`;
  const totalDays = Math.floor(totalHours / 24);
  return `${totalDays}d 前`;
}

// Safe compatibility fallback ONLY for legacy snapshots produced before declarative `snapshot.harnesses`.
const LEGACY_SNAPSHOT_BADGES = Object.freeze({
  claude: 'Claude',
  codex: 'Codex',
  cursor: 'Cursor',
});

let activeHarnessIndex = null;

function normalizeBadgeObject(raw, fallbackId = '') {
  if (!raw || typeof raw !== 'object') return null;
  if (raw.show === false) return null;
  const label = typeof raw.label === 'string' ? raw.label.trim() : '';
  if (!label) return null;
  const id = String(raw.id || fallbackId).trim().toLowerCase();
  if (!id) return null;
  const tone = typeof raw.tone === 'string' && raw.tone.trim() ? raw.tone.trim() : '';
  return tone ? { id, label, tone } : { id, label };
}

function buildHarnessBadgeIndex(rawRegistry) {
  if (!rawRegistry || typeof rawRegistry !== 'object') return null;
  const entries = Array.isArray(rawRegistry)
    ? rawRegistry
    : Object.entries(rawRegistry).map(([k, v]) => (v && typeof v === 'object' ? { harnessId: k, ...v } : null));
  const byId = new Map();
  const aliasToId = new Map();
  for (const item of entries) {
    if (!item || typeof item !== 'object') continue;
    const hid = String(item.harnessId || item.id || '').trim().toLowerCase();
    if (!hid) continue;
    const rawBadge = item.badge && typeof item.badge === 'object' ? item.badge : item;
    byId.set(hid, normalizeBadgeObject(rawBadge, hid));
    aliasToId.set(hid, hid);
    if (Array.isArray(item.aliases)) {
      for (const alias of item.aliases) {
        const ak = String(alias || '').trim().toLowerCase();
        if (ak && !aliasToId.has(ak)) aliasToId.set(ak, hid);
      }
    }
  }
  return { byId, aliasToId };
}

export function setHarnessMetadata(harnesses) {
  activeHarnessIndex = harnesses ? buildHarnessBadgeIndex(harnesses) : null;
  return activeHarnessIndex !== null;
}

export function resetHarnessMetadata() {
  activeHarnessIndex = null;
}

export function formatHarnessBadge(harness, harnessRegistry = null) {
  if (harness && typeof harness === 'object') {
    if ('harnessBadge' in harness) {
      if (harness.harnessBadge === null) return null;
      if (harness.harnessBadge && typeof harness.harnessBadge === 'object') {
        return normalizeBadgeObject(harness.harnessBadge, harness.harness || '');
      }
      return formatHarnessBadge(harness.harness, harnessRegistry);
    }
    return normalizeBadgeObject(harness);
  }

  const key = String(harness ?? '').trim().toLowerCase();
  if (!key) return null;

  const index = harnessRegistry ? buildHarnessBadgeIndex(harnessRegistry) : activeHarnessIndex;
  if (index) {
    const canonical = index.aliasToId.get(key);
    if (!canonical) return null;
    return index.byId.get(canonical) || null;
  }

  if (key === 'antigravity') return null;
  const legacyLabel = LEGACY_SNAPSHOT_BADGES[key];
  if (!legacyLabel) return null;
  return { id: key, label: legacyLabel };
}

export function formatElapsedCompact(ms) {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms < 0) return '';
  const totalMin = Math.floor(ms / 60_000);
  if (totalMin < 1) return '<1m';
  if (totalMin < 60) return `${totalMin}m`;
  const totalHours = Math.floor(totalMin / 60);
  const remMin = totalMin % 60;
  if (totalHours < 24) {
    return remMin > 0 ? `${totalHours}h${remMin}m` : `${totalHours}h`;
  }
  const days = Math.floor(totalHours / 24);
  const remHours = totalHours % 24;
  return remHours > 0 ? `${days}d${remHours}h` : `${days}d`;
}

export function formatHealthBadge(task) {
  const status = String(task?.healthStatus || 'active').trim().toLowerCase();
  if (status === 'ready_to_collect') {
    return {
      status: 'ready_to_collect',
      label: '待验收',
      tone: 'ready',
      summaryFile:
        typeof task?.readySummaryFile === 'string' && task.readySummaryFile.trim()
          ? task.readySummaryFile.trim()
          : null,
    };
  }
  if (status === 'stalled') {
    const elapsed = formatElapsedCompact(task?.elapsedMs);
    return {
      status: 'stalled',
      label: elapsed ? `疑似停滞 · ${elapsed}` : '疑似停滞',
      tone: 'amber',
      summaryFile: null,
    };
  }
  if (status === 'blocked') {
    const deps = Array.isArray(task?.blockingDeps)
      ? task.blockingDeps.map((d) => String(d || '').trim()).filter(Boolean)
      : [];
    return {
      status: 'blocked',
      label: deps.length > 0 ? `等 ${deps.join(', ')}` : '等待前置',
      tone: 'muted',
      summaryFile: null,
    };
  }
  if (status === 'next_ready') {
    return { status: 'next_ready', label: '可启动', tone: 'accent', summaryFile: null };
  }
  return { status: 'active', label: '', tone: 'neutral', summaryFile: null };
}

function clipText(str, maxLen = 28) {
  const clean = String(str ?? '').replace(/\s+/g, ' ').trim();
  if (!clean) return '';
  if (clean.length <= maxLen) return clean;
  return `${clean.slice(0, maxLen - 1)}…`;
}

export function formatUndoSummary(pendingUndos) {
  if (!Array.isArray(pendingUndos) || pendingUndos.length === 0) return '';
  const latest = pendingUndos[pendingUndos.length - 1];
  const lead = String(latest?.item?.leadName || '').trim();
  const choice = clipText(latest?.selectedOption || latest?.note || latest?.item?.title || '', 28);
  const target = [lead, choice].filter(Boolean).join(' · ');

  if (pendingUndos.length === 1) {
    return target ? `已发 ${target}` : '已发送决定';
  }
  return target ? `已发 ${pendingUndos.length} 项 · 最新：${target}` : `已发 ${pendingUndos.length} 项`;
}

function formatSnoozeDurationLabel(duration) {
  switch (String(duration || '').trim().toLowerCase()) {
    case '15m': return '15 分钟后';
    case '1h': return '1 小时后';
    case 'tomorrow': return '明天上午';
    default: return duration ? String(duration) : '';
  }
}

export function formatAuditEvent(event, nowMs = Date.now()) {
  const type = String(event?.type || '').trim();
  const ts = typeof event?.ts === 'number' && Number.isFinite(event.ts) ? event.ts : null;
  const timeLabel = ts !== null ? formatRelativeTime(ts, nowMs) : '';

  if (type === 'decision_sent') {
    const subject = clipText(event.title || event.decisionId || '', 24);
    const decision = clipText(event.selectedOption || event.note || '', 24);
    return {
      type,
      action: '已拍板',
      tone: 'accent',
      detail: [subject, decision].filter(Boolean).join(' · '),
      deliveryLabel: event.delivery === 'inbox_queued' ? 'inbox' : '',
      ts,
      timeLabel,
    };
  }
  if (type === 'decision_snoozed') {
    const dur = formatSnoozeDurationLabel(event.duration);
    return {
      type,
      action: '已延后',
      tone: 'muted',
      detail: [event.decisionId || '', dur].filter(Boolean).join(' · '),
      deliveryLabel: '',
      ts,
      timeLabel,
    };
  }
  if (type === 'ack_cleared') {
    return {
      type,
      action: '放回队列',
      tone: 'amber',
      detail: event.all ? `全部 (${event.clearedCount || 0})` : String(event.decisionId || '').trim(),
      deliveryLabel: '',
      ts,
      timeLabel,
    };
  }
  return {
    type,
    action: type || '流转',
    tone: 'muted',
    detail: clipText(event?.title || event?.decisionId || '', 32),
    deliveryLabel: '',
    ts,
    timeLabel,
  };
}

export function formatUpdateMenuDescriptor(updateStatus, { busy = false, phase = 'idle' } = {}) {
  if (busy && phase === 'applying') {
    return { isAvailable: true, isDriftOnly: false, label: '正在更新并同步插件…', meta: '', highlight: true, disabled: true };
  }
  if (busy && phase === 'restarting') {
    return { isAvailable: true, isDriftOnly: false, label: '正在热重启面板…', meta: '', highlight: true, disabled: true };
  }

  const st = updateStatus && typeof updateStatus === 'object' ? updateStatus : null;
  const off = st?.mode === 'off' || st?.status === 'off';
  const hasRemote = Boolean(
    st && !off && !st.restarting &&
      (st.status === 'update_available' || (st.available === true && st.behindCount > 0 && st.canFastForward)),
  );
  const hasDrift = Boolean(
    st && !off && !st.restarting &&
      (st.status === 'drift_detected' ||
        (st.driftDetected === true && st.status !== 'synced_local' && st.status !== 'updated')),
  );

  if (hasRemote) {
    const meta = st.remoteVersion ? `v${st.remoteVersion}` : st.behindCount > 0 ? `+${st.behindCount}` : '新版本';
    return { isAvailable: true, isDriftOnly: false, label: '发现新版本 · 一键更新', meta, highlight: true, disabled: Boolean(busy) };
  }
  if (hasDrift) {
    const meta = st.localVersion ? `v${st.localVersion}` : '同步';
    return { isAvailable: true, isDriftOnly: true, label: '本地代码已更新 · 同步插件', meta, highlight: true, disabled: Boolean(busy) };
  }

  let meta = '';
  if (busy && phase === 'checking') meta = '检查中…';
  else if (st?.status === 'up_to_date') meta = '已是最新';
  else if (st?.status === 'off' || st?.mode === 'off') meta = '已关闭';
  else if (st?.installedVersion || st?.localVersion) meta = `v${st.installedVersion || st.localVersion}`;

  return { isAvailable: false, isDriftOnly: false, label: '检查更新', meta, highlight: false, disabled: Boolean(busy) };
}
