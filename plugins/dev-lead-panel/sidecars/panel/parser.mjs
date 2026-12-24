/**
 * Lenient Markdown parser for ~/.local/share/dev-lead/<instance>/state.md.
 * Zero external dependencies — Node.js standard library ESM only.
 */

import { createHash } from 'node:crypto';
import { existsSync, readFileSync, readdirSync, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { basename, extname, isAbsolute, join, resolve as resolvePath } from 'node:path';
import { pathToFileURL } from 'node:url';

const VIDEO_EXTS = new Set(['.mp4', '.mov', '.webm', '.m4v']);
const IMAGE_EXTS = new Set(['.png', '.jpg', '.jpeg', '.webp', '.gif', '.svg']);
const REPORT_EXTS = new Set(['.md', '.markdown', '.txt']);

const PLACEHOLDER_RE = /^(?:[（(]\s*无\s*[）)]|无|暂无|none|n\/a|-|—|–|\.{3})$/i;
const SINCE_TOKEN_RE =
  /`?since\s*[:：]\s*(\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?|\d{2}-\d{2}\s+\d{2}:\d{2})`?/gi;
const LINK_RE = /\[([^\]]+)\]\(([^)\n]+)\)/g;
const ISSUE_LABEL_RE = /^(?:issue|pr|mr|bug|ticket|单号|工单)?\s*#(\d+)$/i;
const BACKTICK_ISSUE_RE = /`#(\d+)`/g;
const INLINE_ISSUE_RE = /(?:^|[\s（([·•\-—–])#(\d+)(?=$|[\s）)\],，。.;；:：·•])/g;
const EVIDENCE_PREFIX_RE = /^(?:\*\*)?(?:证据|附件|链接|参考|Evidence|Links?)(?:\*\*)?\s*[:：](?:\*\*)?\s*(.*)$/i;
const OPTIONS_PREFIX_RE = /^(?:\*\*)?(?:选项|方案|可选|Options?)(?:\*\*)?\s*[:：](?:\*\*)?\s*(.*)$/i;
const LABELED_OPTION_SUBLINE_RE =
  /^(?:\*\*)?(?:[★⭐☆]\s*)?(?:(推荐)\s+)?((?:选项|方案|Option)\s*[A-Za-z0-9]+)(?:\s*[（(]\s*(推荐|recommended)\s*[）)])?(?:\*\*)?\s*[:：](?:\*\*)?\s*(.+)$/i;
const BODY_LABEL_PREFIX_RE =
  /^(?:\*\*)?(?:背景|原因|现状|风险|影响范围|影响|说明|详情|上下文|补充|交付关口|Context|Background|Reason|Risk|Impact)(?:\*\*)?\s*[:：](?:\*\*)?\s*/i;
const NOISE_TAG_RE = /(?:^|\s)(?:\[交付关口\]|【交付关口】)(?=\s|$)/g;
const LEADING_DECORATION_RE =
  /^(?:[\u{1F300}-\u{1FAFF}\u{2600}-\u{27BF}\uFE0F\u200D▷▶≡◫↗★⭐☆•·\-—–]+\s*)+/u;

export function getDevLeadHome(override) {
  const raw = (override ?? process.env.DEV_LEAD_HOME ?? '').trim();
  if (raw) {
    if (raw === '~') return homedir();
    if (raw.startsWith('~/')) return join(homedir(), raw.slice(2));
    return resolvePath(raw);
  }
  return join(homedir(), '.local', 'share', 'dev-lead');
}

export function parseSinceTimestamp(raw, nowMs = Date.now()) {
  if (typeof raw !== 'string') return null;
  const s = raw.trim();
  if (!s) return null;

  // Full ISO with timezone offset or Z
  if (/^\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})$/i.test(s)) {
    const ms = Date.parse(s.replace(' ', 'T'));
    return Number.isFinite(ms) ? ms : null;
  }

  // Local YYYY-MM-DD HH:MM(:SS)
  const fullLocal = /^(\d{4})-(\d{2})-(\d{2})[T\s](\d{2}):(\d{2})(?::(\d{2}))?$/.exec(s);
  if (fullLocal) {
    const [, y, mo, d, h, mi, sec] = fullLocal;
    const ms = new Date(
      Number(y),
      Number(mo) - 1,
      Number(d),
      Number(h),
      Number(mi),
      sec ? Number(sec) : 0,
      0,
    ).getTime();
    return Number.isFinite(ms) ? ms : null;
  }

  // Short MM-DD HH:MM (infer current year, roll back if > 24h in future)
  const shortLocal = /^(\d{2})-(\d{2})\s+(\d{2}):(\d{2})$/.exec(s);
  if (shortLocal) {
    const [, mo, d, h, mi] = shortLocal;
    const nowDate = new Date(nowMs);
    let year = nowDate.getFullYear();
    let ms = new Date(year, Number(mo) - 1, Number(d), Number(h), Number(mi), 0, 0).getTime();
    if (ms - nowMs > 24 * 60 * 60 * 1000) {
      ms = new Date(year - 1, Number(mo) - 1, Number(d), Number(h), Number(mi), 0, 0).getTime();
    }
    return Number.isFinite(ms) ? ms : null;
  }

  return null;
}

function cleanLinkTarget(rawTarget) {
  let target = String(rawTarget || '').trim();
  if (target.startsWith('<') && target.endsWith('>')) {
    target = target.slice(1, -1).trim();
  }
  // Strip optional markdown title: target "title"
  const titleMatch = /^(\S+)\s+["'].*["']$/.exec(target);
  if (titleMatch) {
    target = titleMatch[1];
  }
  return target;
}

function extractLinksFromText(text) {
  const links = [];
  LINK_RE.lastIndex = 0;
  let match;
  while ((match = LINK_RE.exec(text)) !== null) {
    const label = match[1].trim();
    const target = cleanLinkTarget(match[2]);
    if (label && target) {
      links.push({ label, target, raw: match[0] });
    }
  }
  return links;
}

function isLinkOnlyLine(text) {
  const links = extractLinksFromText(text);
  if (links.length === 0) return false;
  const stripped = text.replace(LINK_RE, '').replace(/[|｜/,、;；\s·•]+/g, '');
  return stripped.length === 0;
}

function stripInlineLinksToLabels(text) {
  return text.replace(LINK_RE, (_, label) => label.trim());
}

function stripSinceTokens(text, nowMs) {
  let foundMs = null;
  SINCE_TOKEN_RE.lastIndex = 0;
  const cleaned = text.replace(SINCE_TOKEN_RE, (_, tsStr) => {
    if (foundMs === null) {
      const parsed = parseSinceTimestamp(tsStr, nowMs);
      if (parsed !== null) foundMs = parsed;
    }
    return '';
  });
  return { cleaned: cleaned.replace(/\s{2,}/g, ' ').trim(), sinceMs: foundMs };
}

function isHttpUrl(target) {
  return /^https?:\/\//i.test(target);
}

function resolveLocalPath(rawTarget, leadDir) {
  let p = rawTarget.trim();
  if (p.startsWith('file://')) {
    try {
      p = decodeURIComponent(new URL(p).pathname);
    } catch {
      p = p.slice('file://'.length);
    }
  }
  if (p === '~') return homedir();
  if (p.startsWith('~/')) return join(homedir(), p.slice(2));
  if (isAbsolute(p)) return resolvePath(p);
  return resolvePath(leadDir, p);
}

function classifyEvidence(link, leadDir) {
  const rawLabel = link.label.replace(LEADING_DECORATION_RE, '').trim();
  const target = link.target;

  if (isHttpUrl(target)) {
    let fallback = target;
    try {
      fallback = new URL(target).hostname;
    } catch {
      // Keep raw target.
    }
    return {
      kind: 'link',
      label: rawLabel || fallback,
      url: target,
      rawTarget: target,
    };
  }

  const absPath = resolveLocalPath(target, leadDir);
  const ext = extname(absPath.split(/[?#]/)[0]).toLowerCase();
  let kind = 'report';
  let defaultLabel = basename(absPath) || '文件';
  if (VIDEO_EXTS.has(ext)) {
    kind = 'video';
    defaultLabel = '录屏';
  } else if (IMAGE_EXTS.has(ext)) {
    kind = 'image';
    defaultLabel = '截图';
  } else if (REPORT_EXTS.has(ext)) {
    kind = 'report';
    defaultLabel = '详报';
  }

  return {
    kind,
    label: rawLabel || defaultLabel,
    path: absPath,
    rawTarget: target,
    fileUri: pathToFileURL(absPath).href,
    exists: existsSync(absPath),
  };
}

function parseOptionSegment(segment) {
  let text = String(segment || '').trim();
  if (!text) return null;
  let recommended = false;

  if (/^[★⭐☆]\s*/.test(text) || /\s*[★⭐☆]$/.test(text)) {
    recommended = true;
    text = text.replace(/^[★⭐☆]+\s*/, '').replace(/\s*[★⭐☆]+$/, '');
  }
  if (/[（(\[]\s*(?:推荐|recommended)\s*[）)\]]/i.test(text)) {
    recommended = true;
    text = text.replace(/\s*[（(\[]\s*(?:推荐|recommended)\s*[）)\]]\s*/gi, ' ');
  }
  if (/(?:^|\s)推荐$/.test(text) && text.trim() !== '推荐') {
    recommended = true;
    text = text.replace(/\s+推荐$/, '');
  }

  // Strip surrounding markdown bold/code markers
  text = text.replace(/^\*\*(.+)\*\*$/, '$1').replace(/^`(.+)`$/, '$1').trim();
  if (!text) return null;
  return { label: text, recommended };
}

function parseOptionsFromLine(rawOptionsText) {
  const parts = rawOptionsText.split(/[|｜]/);
  const options = [];
  for (const part of parts) {
    const opt = parseOptionSegment(part);
    if (opt) options.push(opt);
  }
  return options;
}

function extractIdAndTitle(rawHeader) {
  let working = rawHeader.trim();
  let inlineBody = '';
  let decisionId = '';

  // Pattern A: **bold segment**：trailing description  OR  **bold segment** trailing
  const boldWithColon = /^\*\*([^*]+)\*\*\s*[:：]\s*(.+)$/.exec(working);
  const boldOnly = !boldWithColon ? /^\*\*([^*]+)\*\*\s*(.*)$/.exec(working) : null;

  let candidateTitle = working;

  if (boldWithColon) {
    const boldInner = boldWithColon[1].trim();
    const afterColon = boldWithColon[2].trim();
    // Case A1: bold part is just an ID like **P1**：要不要修复？
    if (/^(?:P\d+|T\d+(?:-\d+)?|D\d+)$/i.test(boldInner)) {
      decisionId = boldInner.toUpperCase();
      candidateTitle = afterColon;
    } else {
      // Case A2: **P1（标题）**：一段描述...  or  **标题**：一段描述...
      candidateTitle = boldInner;
      inlineBody = afterColon;
    }
  } else if (boldOnly) {
    candidateTitle = boldOnly[1].trim();
    const trailing = boldOnly[2].trim();
    if (trailing) {
      // Trailing non-empty text after bold header becomes body unless it's punctuation
      const cleanedTrailing = trailing.replace(/^[:：—–\-·•]\s*/, '').trim();
      if (cleanedTrailing) inlineBody = cleanedTrailing;
    }
  }

  // Strip ID prefixes such as "P1 · ", "P1：", "P1（标题）", "T17 - "
  const parenIdMatch = /^(P\d+|T\d+(?:-\d+)?|D\d+)\s*[（(]([^）)]+)[）)]\s*(.*)$/i.exec(candidateTitle);
  if (parenIdMatch) {
    if (!decisionId) decisionId = parenIdMatch[1].toUpperCase();
    const inside = parenIdMatch[2].trim();
    const rest = parenIdMatch[3].replace(/^[:：—–\-·•]\s*/, '').trim();
    candidateTitle = rest ? `${inside} ${rest}` : inside;
  } else {
    const sepIdMatch = /^(P\d+|T\d+(?:-\d+)?|D\d+)\s*(?:[·•:：\-—–]\s*|\s+)(.+)$/i.exec(candidateTitle);
    if (sepIdMatch) {
      if (!decisionId) decisionId = sepIdMatch[1].toUpperCase();
      candidateTitle = sepIdMatch[2].trim();
    } else if (!decisionId && /^(P\d+|T\d+(?:-\d+)?|D\d+)$/i.test(candidateTitle)) {
      decisionId = candidateTitle.toUpperCase();
      candidateTitle = inlineBody;
      inlineBody = '';
    }
  }

  // Clean noise tags and markdown syntax from title
  let cleanTitle = stripInlineLinksToLabels(candidateTitle)
    .replace(NOISE_TAG_RE, ' ')
    .replace(/\*\*([^*]+)\*\*/g, '$1')
    .replace(/^[:：·•\-—–\s]+/, '')
    .replace(/\s{2,}/g, ' ')
    .trim();

  // If title ended up empty, fall back to inlineBody
  if (!cleanTitle && inlineBody) {
    cleanTitle = stripInlineLinksToLabels(inlineBody).replace(/\*\*([^*]+)\*\*/g, '$1').trim();
    inlineBody = '';
  }

  return { decisionId, title: cleanTitle, inlineBody };
}

function stableFallbackId(leadName, title) {
  const hash = createHash('sha256').update(`${leadName}\0${title}`).digest('hex').slice(0, 6);
  return `D-${hash}`;
}

function urlMatchesIssueNumber(url, num) {
  if (!isHttpUrl(url) || !num) return false;
  const re = new RegExp(`(?:issues|pulls|pull|merge_requests|mr|bugs|tickets|workitems)\\/${num}(?:[/?#]|$)`, 'i');
  if (re.test(url)) return true;
  const tailRe = new RegExp(`\\/${num}(?:[?#].*)?$`);
  return tailRe.test(url);
}

function parseDecisionBlock({ blockLines, leadName, owner, leadDir, fallbackSinceMs, nowMs }) {
  const rawMarkdown = blockLines.join('\n');
  const firstLineRaw = blockLines[0].replace(/^\s*[-*]\s+/, '').trim();
  if (!firstLineRaw || PLACEHOLDER_RE.test(firstLineRaw)) return null;

  let sinceMs = null;
  const allLinks = [];
  let primaryIssueNum = null;

  // 1. Extract since token and links from header line
  const headerLinks = extractLinksFromText(firstLineRaw);
  allLinks.push(...headerLinks);

  const headerSince = stripSinceTokens(firstLineRaw, nowMs);
  if (headerSince.sinceMs !== null) sinceMs = headerSince.sinceMs;
  let cleanedHeader = headerSince.cleaned;

  // Extract backtick issue tags like `#1042` and remove them from display header
  BACKTICK_ISSUE_RE.lastIndex = 0;
  cleanedHeader = cleanedHeader.replace(BACKTICK_ISSUE_RE, (_, num) => {
    if (!primaryIssueNum) primaryIssueNum = num;
    return '';
  });

  // Also detect plain #1042 in header (strip only if trailing metadata token)
  const trailingPlainIssue = /\s+#(\d+)\s*$/.exec(cleanedHeader);
  if (trailingPlainIssue) {
    if (!primaryIssueNum) primaryIssueNum = trailingPlainIssue[1];
    cleanedHeader = cleanedHeader.slice(0, trailingPlainIssue.index).trim();
  } else if (!primaryIssueNum) {
    INLINE_ISSUE_RE.lastIndex = 0;
    const inlineMatch = INLINE_ISSUE_RE.exec(cleanedHeader);
    if (inlineMatch) primaryIssueNum = inlineMatch[1];
  }

  // Strip issue-only markdown links from header text if at the end (e.g. `[#1042](https://...)`)
  cleanedHeader = cleanedHeader
    .replace(/\s*\[(?:issue|pr|mr|bug|ticket|单号|工单)?\s*#(\d+)\]\([^)\n]+\)\s*$/i, (_, num) => {
      if (!primaryIssueNum) primaryIssueNum = num;
      return '';
    })
    .trim();

  const { decisionId: rawId, title, inlineBody } = extractIdAndTitle(cleanedHeader);
  if (!title) return null;

  const bodyLines = [];
  const options = [];

  if (inlineBody) {
    const cleanInline = inlineBody.replace(BODY_LABEL_PREFIX_RE, '').trim();
    if (cleanInline && !isLinkOnlyLine(cleanInline)) {
      bodyLines.push(stripInlineLinksToLabels(cleanInline).replace(/\*\*([^*]+)\*\*/g, '$1').trim());
    }
  }

  // 2. Parse sub-lines
  let inNestedOptions = false;
  let nestedOptionsIndent = -1;

  for (let i = 1; i < blockLines.length; i += 1) {
    const rawSub = blockLines[i];
    if (!rawSub.trim()) continue;

    const indent = rawSub.length - rawSub.trimStart().length;
    const subContent = rawSub.trim().replace(/^[-*]\s+/, '').trim();
    if (!subContent) continue;

    const subSince = stripSinceTokens(subContent, nowMs);
    if (sinceMs === null && subSince.sinceMs !== null) sinceMs = subSince.sinceMs;
    const text = subSince.cleaned;
    if (!text) continue;

    if (inNestedOptions) {
      if (indent > nestedOptionsIndent) {
        const opt = parseOptionSegment(text);
        if (opt) options.push(opt);
        continue;
      }
      inNestedOptions = false;
      nestedOptionsIndent = -1;
    }

    const evMatch = EVIDENCE_PREFIX_RE.exec(text);
    if (evMatch) {
      const evContent = evMatch[1].trim();
      allLinks.push(...extractLinksFromText(evContent));
      continue;
    }

    const optMatch = OPTIONS_PREFIX_RE.exec(text);
    if (optMatch) {
      const optContent = optMatch[1].trim();
      if (optContent) {
        options.push(...parseOptionsFromLine(optContent));
      } else {
        inNestedOptions = true;
        nestedOptionsIndent = indent;
      }
      continue;
    }

    // Legacy per-bullet options such as `- **推荐 选项 A**：...` / `- **选项 B**：...`
    // Extract clickable chip while keeping the explanation line in bodyLines.
    const labeledOptMatch = LABELED_OPTION_SUBLINE_RE.exec(text);
    if (labeledOptMatch) {
      const hasLeadingStar = /^(?:\*\*)?[★⭐☆]/.test(text);
      const isRec = Boolean(hasLeadingStar || labeledOptMatch[1] || labeledOptMatch[3]);
      const optLabel = labeledOptMatch[2].replace(/\s+/g, ' ').trim();
      if (optLabel && !options.some((o) => o.label === optLabel)) {
        options.push({ label: optLabel, recommended: isRec });
      }
    }

    // Body / context line
    const subLinks = extractLinksFromText(text);
    allLinks.push(...subLinks);

    if (subLinks.length > 0 && isLinkOnlyLine(text)) {
      continue;
    }

    const cleanedBody = stripInlineLinksToLabels(text)
      .replace(BODY_LABEL_PREFIX_RE, '')
      .replace(NOISE_TAG_RE, ' ')
      .replace(/\*\*([^*]+)\*\*/g, '$1')
      .trim();

    if (cleanedBody) {
      bodyLines.push(cleanedBody);
    }
  }

  // 3. Resolve primary issue & merge matching URL; exclude issue link from evidences
  let issueUrl = null;
  const evidenceLinks = [];

  for (const link of allLinks) {
    const issueLabelMatch = ISSUE_LABEL_RE.exec(link.label.trim());
    if (issueLabelMatch) {
      const num = issueLabelMatch[1];
      if (!primaryIssueNum) primaryIssueNum = num;
      if (num === primaryIssueNum) {
        if (!issueUrl && isHttpUrl(link.target)) issueUrl = link.target;
        continue; // Merged into top meta issue link — never duplicate in evidence bar!
      }
    }
    if (primaryIssueNum && isHttpUrl(link.target) && urlMatchesIssueNumber(link.target, primaryIssueNum)) {
      if (!issueUrl) issueUrl = link.target;
      continue;
    }
    evidenceLinks.push(link);
  }

  const issue = primaryIssueNum ? { id: `#${primaryIssueNum}`, url: issueUrl } : null;

  // 4. Classify and deduplicate evidences
  const evidences = [];
  const seenEv = new Set();
  for (const link of evidenceLinks) {
    const ev = classifyEvidence(link, leadDir);
    const dedupKey = `${ev.kind}:${ev.path || ev.url}`;
    if (seenEv.has(dedupKey)) continue;
    seenEv.add(dedupKey);
    evidences.push(ev);
  }

  const resolvedSinceMs = sinceMs !== null ? sinceMs : fallbackSinceMs;
  const sinceSource = sinceMs !== null ? 'explicit' : 'mtime';
  const decisionId = rawId || stableFallbackId(leadName, title);

  return {
    leadName,
    owner: owner || '',
    decisionId,
    title,
    body: bodyLines.join('\n'),
    bodyLines,
    issue,
    sinceMs: resolvedSinceMs,
    sinceIso: new Date(resolvedSinceMs).toISOString(),
    sinceSource,
    options,
    evidences,
    rawMarkdown,
  };
}

/**
 * Parse a single state.md string into sections + structured pending decisions.
 */
export function parseStateMarkdown(text, { leadName = '', owner = '', leadDir = '', fallbackSinceMs = Date.now(), nowMs = Date.now() } = {}) {
  const sections = {};
  let currentSection = '';
  let header = '';
  let updatedAt = '';

  const lines = String(text || '').split(/\r?\n/);
  const pendingSectionLines = [];
  let inPendingSection = false;

  for (const rawLine of lines) {
    const trimmed = rawLine.trim();
    if (!currentSection) {
      const hMatch = /^专属前缀[:：]\s*(.+)$/.exec(trimmed);
      if (hMatch) header = hMatch[1].trim();
      const uMatch = /^更新时间[:：]\s*(.+)$/.exec(trimmed);
      if (uMatch) updatedAt = uMatch[1].trim();
    }

    const secMatch = /^##\s+(.+)$/.exec(trimmed);
    if (secMatch) {
      currentSection = secMatch[1].trim();
      if (!sections[currentSection]) sections[currentSection] = [];
      inPendingSection = /^待拍板(?:\s|$|[（(])/.test(currentSection);
      continue;
    }

    if (currentSection && trimmed) {
      sections[currentSection].push(rawLine);
    }
    if (inPendingSection) {
      pendingSectionLines.push(rawLine);
    }
  }

  // Group pending section lines into top-level bullet blocks
  const blocks = [];
  let currentBlock = null;

  for (const rawLine of pendingSectionLines) {
    if (!rawLine.trim()) continue;
    // Skip HTML comments
    if (/^\s*<!--.*-->\s*$/.test(rawLine)) continue;

    const isTopLevelBullet = /^[-*]\s+/.test(rawLine) || (/^ [-*]\s+/.test(rawLine) && !currentBlock);
    if (isTopLevelBullet) {
      if (currentBlock) blocks.push(currentBlock);
      currentBlock = [rawLine];
    } else if (currentBlock) {
      currentBlock.push(rawLine);
    }
  }
  if (currentBlock) blocks.push(currentBlock);

  const decisions = [];
  const usedKeys = new Set();

  for (const blockLines of blocks) {
    const parsed = parseDecisionBlock({
      blockLines,
      leadName,
      owner,
      leadDir: leadDir || process.cwd(),
      fallbackSinceMs,
      nowMs,
    });
    if (!parsed) continue;

    let uniqueId = parsed.decisionId;
    let key = `${leadName}::${uniqueId}`;
    let suffix = 2;
    while (usedKeys.has(key)) {
      uniqueId = `${parsed.decisionId}-${suffix}`;
      key = `${leadName}::${uniqueId}`;
      suffix += 1;
    }
    usedKeys.add(key);

    decisions.push({
      key,
      ...parsed,
    });
  }

  // Legacy flat list for backwards compatibility with GET /api/state
  const pendingRaw = sections['待拍板'] || [];
  const pendingDecisions = pendingRaw
    .filter((line) => /^[-*]\s+/.test(line))
    .map((line) => line.replace(/^\s*[-*]\s*/, '').trim())
    .filter((item) => item && !PLACEHOLDER_RE.test(item));

  return {
    header,
    updatedAt,
    sections,
    pendingDecisions,
    decisions,
  };
}

/**
 * Scan all dev-lead instances under DEV_LEAD_HOME.
 */
export function scanDevLeadHome(devLeadHome, { nowMs = Date.now() } = {}) {
  const instances = [];
  if (!devLeadHome || !existsSync(devLeadHome)) {
    return instances;
  }

  let entries = [];
  try {
    entries = readdirSync(devLeadHome, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name));
  } catch {
    return instances;
  }

  for (const entry of entries) {
    if (!entry.isDirectory() || entry.name.startsWith('.')) continue;
    const instDir = join(devLeadHome, entry.name);
    const stateFile = join(instDir, 'state.md');
    if (!existsSync(stateFile)) continue;

    let owner = '';
    try {
      const ownerFile = join(instDir, '.owner');
      if (existsSync(ownerFile)) {
        owner = readFileSync(ownerFile, 'utf-8').trim();
      }
    } catch {
      owner = '';
    }

    let raw = '';
    let stateMtimeMs = nowMs;
    try {
      raw = readFileSync(stateFile, 'utf-8');
      stateMtimeMs = statSync(stateFile).mtimeMs;
    } catch {
      raw = '';
    }

    const parsed = parseStateMarkdown(raw, {
      leadName: entry.name,
      owner,
      leadDir: instDir,
      fallbackSinceMs: stateMtimeMs,
      nowMs,
    });

    instances.push({
      name: entry.name,
      dir: instDir,
      stateFile,
      stateMtimeMs,
      owner,
      header: parsed.header,
      updatedAt: parsed.updatedAt,
      raw,
      parsed,
      pendingCount: parsed.decisions.length,
    });
  }

  return instances;
}
