/**
 * Frontend Pure Presentation Layer — Escaping, time formatting, and XSS-safe Markdown renderer.
 * Zero DOM or browser global dependencies; directly unit-testable in Node.
 */

export function escHtml(str) {
  return String(str ?? '').replace(/[&<>"']/g, (ch) => {
    switch (ch) {
      case '&': return '&amp;';
      case '<': return '&lt;';
      case '>': return '&gt;';
      case '"': return '&quot;';
      case "'": return '&#39;';
      default: return ch;
    }
  });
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

export function renderSafeInline(escapedText) {
  // Input MUST already be HTML-escaped via escHtml.
  let out = escapedText;
  const codeSlots = [];
  out = out.replace(/`([^`\n]+)`/g, (_, code) => {
    const idx = codeSlots.length;
    codeSlots.push(`<code>${code}</code>`);
    return `\u0000CODE${idx}\u0000`;
  });
  // Only allow http/https URLs; reject quotes/angle brackets/spaces
  out = out.replace(/\[([^\]]+)\]\((https?:\/\/[^)\s"'<>]+)\)/g, (_, label, href) => {
    return `<a href="${href}" target="_blank" rel="noopener noreferrer">${label}</a>`;
  });
  out = out.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  out = out.replace(/(^|[\s(])\*([^*\n]+)\*(?=[\s).,!?:;]|$)/g, '$1<em>$2</em>');
  out = out.replace(/\u0000CODE(\d+)\u0000/g, (_, i) => codeSlots[Number(i)]);
  return out;
}

export function renderSafeMarkdown(rawMd) {
  const lines = String(rawMd || '').replace(/\r\n?/g, '\n').split('\n');
  const out = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];

    // Fenced code block
    const fence = /^```([A-Za-z0-9_-]*)\s*$/.exec(line);
    if (fence) {
      const codeLines = [];
      i += 1;
      while (i < lines.length && !/^```\s*$/.test(lines[i])) {
        codeLines.push(lines[i]);
        i += 1;
      }
      i += 1;
      out.push(`<pre><code>${escHtml(codeLines.join('\n'))}</code></pre>`);
      continue;
    }

    if (!line.trim()) {
      i += 1;
      continue;
    }

    // Heading
    const heading = /^(#{1,4})\s+(.+)$/.exec(line);
    if (heading) {
      const lvl = heading[1].length;
      out.push(`<h${lvl}>${renderSafeInline(escHtml(heading[2].trim()))}</h${lvl}>`);
      i += 1;
      continue;
    }

    // Horizontal rule
    if (/^([-*_])\1{2,}\s*$/.test(line.trim())) {
      out.push('<hr>');
      i += 1;
      continue;
    }

    // Blockquote
    if (/^>\s?/.test(line)) {
      const qLines = [];
      while (i < lines.length && /^>\s?/.test(lines[i])) {
        qLines.push(lines[i].replace(/^>\s?/, ''));
        i += 1;
      }
      out.push(`<blockquote>${renderSafeInline(escHtml(qLines.join('\n'))).replace(/\n/g, '<br>')}</blockquote>`);
      continue;
    }

    // Simple Markdown table
    if (line.includes('|') && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])) {
      const parseCells = (row) =>
        row
          .trim()
          .replace(/^\|/, '')
          .replace(/\|$/, '')
          .split('|')
          .map((c) => renderSafeInline(escHtml(c.trim())));
      const headers = parseCells(line);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].includes('|') && lines[i].trim()) {
        rows.push(parseCells(lines[i]));
        i += 1;
      }
      const thead = `<thead><tr>${headers.map((h) => `<th>${h}</th>`).join('')}</tr></thead>`;
      const tbody = `<tbody>${rows.map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join('')}</tr>`).join('')}</tbody>`;
      out.push(`<div class="md-table-wrap"><table>${thead}${tbody}</table></div>`);
      continue;
    }

    // Unordered list
    if (/^\s*[-*]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^\s*[-*]\s+/, ''));
        i += 1;
      }
      out.push(`<ul>${items.map((it) => `<li>${renderSafeInline(escHtml(it))}</li>`).join('')}</ul>`);
      continue;
    }

    // Ordered list
    if (/^\s*\d+\.\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^\s*\d+\.\s+/, ''));
        i += 1;
      }
      out.push(`<ol>${items.map((it) => `<li>${renderSafeInline(escHtml(it))}</li>`).join('')}</ol>`);
      continue;
    }

    // Paragraph
    const pLines = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^(#{1,4}\s+|```|>\s?|\s*[-*]\s+|\s*\d+\.\s+|([-*_])\2{2,}\s*$)/.test(lines[i])
    ) {
      pLines.push(lines[i]);
      i += 1;
    }
    out.push(`<p>${renderSafeInline(escHtml(pLines.join('\n'))).replace(/\n/g, '<br>')}</p>`);
  }

  return out.join('\n');
}

const HARNESS_LABELS = {
  claude: 'Claude',
  codex: 'Codex',
  cursor: 'Cursor',
};

export function formatHarnessBadge(harness) {
  const key = String(harness ?? '').trim().toLowerCase();
  if (!key || key === 'antigravity') return null;
  const label = HARNESS_LABELS[key];
  if (!label) return null;
  return { id: key, label };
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
      label: '待收菜',
      tone: 'ready',
      summaryFile: typeof task?.readySummaryFile === 'string' && task.readySummaryFile.trim()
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
    return {
      status: 'next_ready',
      label: '可启动',
      tone: 'accent',
      summaryFile: null,
    };
  }
  return {
    status: 'active',
    label: '',
    tone: 'neutral',
    summaryFile: null,
  };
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
    const detail = [subject, decision].filter(Boolean).join(' · ');
    return {
      type,
      action: '已拍板',
      tone: 'accent',
      detail,
      deliveryLabel: event.delivery === 'inbox_queued' ? 'inbox' : '',
      ts,
      timeLabel,
    };
  }
  if (type === 'decision_snoozed') {
    const dur = formatSnoozeDurationLabel(event.duration);
    const detail = [event.decisionId || '', dur].filter(Boolean).join(' · ');
    return {
      type,
      action: '已延后',
      tone: 'muted',
      detail,
      deliveryLabel: '',
      ts,
      timeLabel,
    };
  }
  if (type === 'ack_cleared') {
    const detail = event.all
      ? `全部 (${event.clearedCount || 0})`
      : String(event.decisionId || '').trim();
    return {
      type,
      action: '放回队列',
      tone: 'amber',
      detail,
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
    return {
      isAvailable: true,
      isDriftOnly: false,
      label: '正在更新并同步插件…',
      meta: '',
      highlight: true,
      disabled: true,
    };
  }
  if (busy && phase === 'restarting') {
    return {
      isAvailable: true,
      isDriftOnly: false,
      label: '正在热重启面板…',
      meta: '',
      highlight: true,
      disabled: true,
    };
  }

  const st = updateStatus && typeof updateStatus === 'object' ? updateStatus : null;
  const off = st?.mode === 'off' || st?.status === 'off';
  const hasRemote = Boolean(
    st &&
      !off &&
      !st.restarting &&
      (st.status === 'update_available' || (st.available === true && st.behindCount > 0 && st.canFastForward)),
  );
  const hasDrift = Boolean(
    st &&
      !off &&
      !st.restarting &&
      (st.status === 'drift_detected' ||
        (st.driftDetected === true && st.status !== 'synced_local' && st.status !== 'updated')),
  );

  if (hasRemote) {
    const meta = st.remoteVersion
      ? `v${st.remoteVersion}`
      : st.behindCount > 0
        ? `+${st.behindCount}`
        : '新版本';
    return {
      isAvailable: true,
      isDriftOnly: false,
      label: '发现新版本 · 一键更新',
      meta,
      highlight: true,
      disabled: Boolean(busy),
    };
  }

  if (hasDrift) {
    const meta = st.localVersion ? `v${st.localVersion}` : '同步';
    return {
      isAvailable: true,
      isDriftOnly: true,
      label: '本地代码已更新 · 同步插件',
      meta,
      highlight: true,
      disabled: Boolean(busy),
    };
  }

  let meta = '';
  if (busy && phase === 'checking') {
    meta = '检查中…';
  } else if (st?.status === 'up_to_date') {
    meta = '已是最新';
  } else if (st?.status === 'off' || st?.mode === 'off') {
    meta = '已关闭';
  } else if (st?.installedVersion || st?.localVersion) {
    meta = `v${st.installedVersion || st.localVersion}`;
  }

  return {
    isAvailable: false,
    isDriftOnly: false,
    label: '检查更新',
    meta,
    highlight: false,
    disabled: Boolean(busy),
  };
}

