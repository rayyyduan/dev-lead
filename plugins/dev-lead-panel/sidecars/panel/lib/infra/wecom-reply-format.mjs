/**
 * Infrastructure Layer — Pure formatter that converts dev-lead replies (including
 * `cat-latex` KaTeX headers & color formulas) into clean WeCom-safe Markdown within
 * the 4000-byte UTF-8 message limit.
 */

export const WECOM_MAX_MARKDOWN_BYTES = 4000;
export const DEFAULT_MAX_REPLY_BYTES = 3800;
const DEFAULT_TRUNCATION_SUFFIX = '\n\n...(内容过长已截断，完整回复请在桌面端查看)';

const KATEX_TRIGGER_RE = /\\(?:color|textcolor|text|texttt|textbf|textit|mathrm)\s*\{/;
const SIZE_CMD_RE = /\\(?:tiny|scriptsize|footnotesize|small|normalsize|large|Large|LARGE|huge|Huge)(?![A-Za-z])[ \t]*/g;
const SPACING_CMD_RE = /\\(?:qquad|quad|[;,:! ])/g;
const ESCAPED_SYMBOL_RE = /\\([%#_$&{}])/g;

function readBalancedGroup(src, openIdx) {
  if (openIdx >= src.length || src[openIdx] !== '{') return null;
  let depth = 0;
  let i = openIdx;
  while (i < src.length) {
    const ch = src[i];
    if (ch === '\\' && i + 1 < src.length) {
      i += 2;
      continue;
    }
    if (ch === '{') depth += 1;
    else if (ch === '}') {
      depth -= 1;
      if (depth === 0) {
        return { content: src.slice(openIdx + 1, i), endIdx: i + 1 };
      }
    }
    i += 1;
  }
  return null;
}

function unwrapLatexCommands(expr) {
  let out = '';
  let i = 0;
  while (i < expr.length) {
    if (expr[i] === '\\') {
      const rest = expr.slice(i);
      const twoArg = /^\\(?:color|textcolor)\s*(?=\{)/.exec(rest);
      if (twoArg) {
        const arg1 = readBalancedGroup(expr, i + twoArg[0].length);
        if (arg1) {
          let nextIdx = arg1.endIdx;
          while (nextIdx < expr.length && /\s/.test(expr[nextIdx])) nextIdx += 1;
          const arg2 = readBalancedGroup(expr, nextIdx);
          if (arg2) {
            out += unwrapLatexCommands(arg2.content);
            i = arg2.endIdx;
            continue;
          }
          i = arg1.endIdx;
          continue;
        }
      }
      const oneArg = /^\\(?:text|texttt|textbf|textit|mathrm)\s*(?=\{)/.exec(rest);
      if (oneArg) {
        const arg1 = readBalancedGroup(expr, i + oneArg[0].length);
        if (arg1) {
          out += unwrapLatexCommands(arg1.content);
          i = arg1.endIdx;
          continue;
        }
      }
    }
    out += expr[i];
    i += 1;
  }
  return out;
}

function cleanMathBody(body) {
  let text = unwrapLatexCommands(body);
  text = text.replace(SIZE_CMD_RE, '');
  text = text.replace(SPACING_CMD_RE, ' ');
  text = text.replace(ESCAPED_SYMBOL_RE, '$1');
  text = text.replace(/[ \t]{2,}/g, ' ').trim();
  return text;
}

function stripKatexFormulas(text) {
  // Display math $$...$$ containing KaTeX formatting commands
  let out = text.replace(/\$\$([\s\S]*?)\$\$/g, (full, body) => {
    if (!KATEX_TRIGGER_RE.test(body)) return full;
    return cleanMathBody(body);
  });
  // Inline math $...$ (single line) containing KaTeX formatting commands
  out = out.replace(/\$([^\n$]+?)\$/g, (full, body) => {
    if (!KATEX_TRIGGER_RE.test(body)) return full;
    return cleanMathBody(body);
  });
  return out;
}

function rewriteNonWebLinks(text) {
  return text.replace(/\[([^\]]+)\]\(([a-z][a-z0-9+.-]*):\/\/[^)\s]+\)/gi, (full, label, scheme) => {
    const lower = scheme.toLowerCase();
    if (lower === 'http' || lower === 'https') return full;
    const cleanLabel = label.trim();
    if (!cleanLabel) return '';
    return cleanLabel.includes('`') ? cleanLabel : `\`${cleanLabel}\``;
  });
}

export function stripDevLeadKatex(rawText) {
  const input = String(rawText || '').replace(/\r\n?/g, '\n');
  if (!input.trim()) return '';

  const placeholders = [];
  const stash = (match) => {
    const token = `\x00CODEBLOCK_${placeholders.length}\x00`;
    placeholders.push(match);
    return token;
  };

  // Protect fenced code blocks first, then inline code spans.
  let protectedText = input.replace(/(^|\n)(`{3,}|~{3,})[^\n]*\n[\s\S]*?\n\2(?=\n|$)/g, stash);
  protectedText = protectedText.replace(/`[^`\n]+`/g, stash);

  protectedText = stripKatexFormulas(protectedText);
  protectedText = rewriteNonWebLinks(protectedText);

  let restored = protectedText.replace(/\x00CODEBLOCK_(\d+)\x00/g, (_, idx) => placeholders[Number(idx)] ?? '');
  restored = restored.replace(/\n{3,}/g, '\n\n').trim();
  return restored;
}

function sliceByUtf8Bytes(str, maxBytes) {
  if (maxBytes <= 0) return '';
  let used = 0;
  let endIndex = 0;
  for (const ch of str) {
    const chBytes = Buffer.byteLength(ch, 'utf-8');
    if (used + chBytes > maxBytes) break;
    used += chBytes;
    endIndex += ch.length;
  }
  return str.slice(0, endIndex);
}

export function truncateUtf8Bytes(
  text,
  maxBytes = DEFAULT_MAX_REPLY_BYTES,
  suffix = DEFAULT_TRUNCATION_SUFFIX,
) {
  const str = String(text || '');
  const limit = Math.max(1, Math.min(WECOM_MAX_MARKDOWN_BYTES, Number(maxBytes) || DEFAULT_MAX_REPLY_BYTES));
  if (Buffer.byteLength(str, 'utf-8') <= limit) return str;

  const suffixBytes = Buffer.byteLength(suffix, 'utf-8');
  if (suffixBytes >= limit) {
    return sliceByUtf8Bytes(str, limit);
  }

  let budget = limit - suffixBytes;
  let prefix = sliceByUtf8Bytes(str, budget);

  // Prefer cutting at a nearby newline when available without losing too much content.
  const lastNl = prefix.lastIndexOf('\n');
  if (lastNl > 0 && lastNl >= Math.floor(prefix.length * 0.6)) {
    prefix = prefix.slice(0, lastNl);
  }

  // Close an unclosed fenced code block so WeCom Markdown stays well-formed.
  const fenceMatches = prefix.match(/^```/gm);
  if (fenceMatches && fenceMatches.length % 2 === 1) {
    const fenceClose = '\n```';
    const closeBytes = Buffer.byteLength(fenceClose, 'utf-8');
    if (Buffer.byteLength(prefix, 'utf-8') + closeBytes + suffixBytes > limit) {
      prefix = sliceByUtf8Bytes(prefix, Math.max(0, limit - suffixBytes - closeBytes));
    }
    prefix = `${prefix.trimEnd()}${fenceClose}`;
  } else {
    prefix = prefix.trimEnd();
  }

  const combined = `${prefix}${suffix}`;
  if (Buffer.byteLength(combined, 'utf-8') <= limit) return combined;
  return `${sliceByUtf8Bytes(prefix, Math.max(0, limit - suffixBytes))}${suffix}`;
}

export function formatWecomReply(rawText, { maxBytes = DEFAULT_MAX_REPLY_BYTES } = {}) {
  const cleaned = stripDevLeadKatex(rawText);
  if (!cleaned) return '';
  return truncateUtf8Bytes(cleaned, maxBytes);
}
