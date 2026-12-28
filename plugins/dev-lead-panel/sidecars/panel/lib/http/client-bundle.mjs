/**
 * HTTP Layer — Zero-dependency lexical-safe ESM -> classic IIFE bundler for `/app.bundle.js`.
 * Keeps `app.js` + `client/*.js` as native ESM while serving one strict classic script
 * compatible with opaque-origin `plugin://` / `blob:` host frames.
 */

import { existsSync, readFileSync, statSync } from 'node:fs';
import { dirname, relative, resolve, sep } from 'node:path';

const REGEX_PREV_KW = new Set(['return', 'case', 'throw', 'in', 'of', 'typeof', 'void', 'delete', 'else', 'do', 'yield', 'await', 'new']);
const REGEX_PREV_CH = new Set(['(', '[', '{', ':', ';', ',', '=', '!', '?', '&', '|', '+', '-', '*', '%', '^', '~', '<', '>']);
const NON_STMT_PREV = new Set(['.', ',', '(', '[', ':']);
const isIdStart = (c) => (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || c === '_' || c === '$';
const isIdPart = (c) => isIdStart(c) || (c >= '0' && c <= '9');

function skipWs(src, i) {
  for (const n = src.length; i < n; ) {
    const c = src[i];
    if (c === ' ' || c === '\t' || c === '\r' || c === '\n') { i += 1; continue; }
    if (c === '/' && src[i + 1] === '/') { const nl = src.indexOf('\n', i + 2); i = nl === -1 ? n : nl + 1; continue; }
    if (c === '/' && src[i + 1] === '*') { const end = src.indexOf('*/', i + 2); i = end === -1 ? n : end + 2; continue; }
    break;
  }
  return i;
}

function scanQuoted(src, i, quote) {
  for (let n = src.length, j = i + 1; j < n; j += 1) {
    if (src[j] === '\\') { j += 1; continue; }
    if (src[j] === quote) return j + 1;
  }
  return src.length;
}

function scanTemplateChunk(src, i, depth, stack) {
  for (const n = src.length; i < n; i += 1) {
    if (src[i] === '\\') { i += 1; continue; }
    if (src[i] === '$' && src[i + 1] === '{') { stack.push(depth); return { i: i + 2, depth: depth + 1, opened: true }; }
    if (src[i] === '`') return { i: i + 1, depth, opened: false };
  }
  return { i: src.length, depth, opened: false };
}

function scanRegex(src, i) {
  let inClass = false;
  for (let n = src.length, j = i + 1; j < n; j += 1) {
    if (src[j] === '\\') { j += 1; continue; }
    if (src[j] === '[') inClass = true;
    else if (src[j] === ']') inClass = false;
    else if (src[j] === '/' && !inClass) {
      for (j += 1; j < n && isIdPart(src[j]); j += 1) {}
      return j;
    }
  }
  return src.length;
}

function parseNamed(raw, moduleId) {
  const clean = raw.replace(/\/\/[^\n]*/g, '').replace(/\/\*[\s\S]*?\*\//g, '').trim();
  if (!clean) return [];
  return clean.split(',').map((s) => s.trim()).filter(Boolean).map((entry) => {
    const m = /^([A-Za-z_$][\w$]*)(?:\s+as\s+([A-Za-z_$][\w$]*))?$/.exec(entry);
    if (!m) throw new Error(`Unsupported ESM specifier "${entry}" in ${moduleId}`);
    return { imported: m[1], local: m[2] || m[1] };
  });
}

function parseFrom(src, idx, moduleId) {
  let i = skipWs(src, idx);
  if (src.slice(i, i + 4) !== 'from' || isIdPart(src[i + 4] || '')) return null;
  i = skipWs(src, i + 4);
  const q = src[i];
  if (q !== "'" && q !== '"') throw new Error(`Expected module specifier after "from" in ${moduleId}`);
  const endQ = src.indexOf(q, i + 1);
  if (endQ === -1) throw new Error(`Unterminated module specifier in ${moduleId}`);
  let end = skipWs(src, endQ + 1);
  if (src[end] === ';') end += 1;
  return { specifier: src.slice(i + 1, endQ), end };
}

function resolveDepId(panelDir, fromId, spec) {
  if (!spec.startsWith('./') && !spec.startsWith('../')) {
    throw new Error(`Unsupported non-relative import "${spec}" in ${fromId}`);
  }
  const abs = resolve(dirname(resolve(panelDir, fromId)), spec);
  const rel = relative(panelDir, abs);
  if (!rel || rel.startsWith('..') || !abs.endsWith('.js') || !existsSync(abs)) {
    throw new Error(`Unresolvable import "${spec}" in ${fromId}`);
  }
  return rel.split(sep).join('/');
}

export function transformEsmModule(src, moduleId, resolveDep) {
  const deps = [], fnExports = [], valExports = [], tplStack = [];
  let out = '', lastEmit = 0, depth = 0, prevTok = '', prevCh = '', atStmt = true;
  const n = src.length;
  const fail = (pos) => { throw new Error(`Unsupported ESM syntax in ${moduleId}: ${src.slice(pos, pos + 60).replace(/\s+/g, ' ').trim()}`); };

  for (let i = 0; i < n; ) {
    const c = src[i];
    if (c === '/' && src[i + 1] === '/') {
      const nl = src.indexOf('\n', i + 2);
      if (nl !== -1 && depth === 0 && !NON_STMT_PREV.has(prevCh)) atStmt = true;
      i = nl === -1 ? n : nl + 1;
      continue;
    }
    if (c === '/' && src[i + 1] === '*') {
      const end = src.indexOf('*/', i + 2);
      if (depth === 0 && !NON_STMT_PREV.has(prevCh) && src.slice(i + 2, end === -1 ? n : end).includes('\n')) atStmt = true;
      i = end === -1 ? n : end + 2;
      continue;
    }
    if (c === "'" || c === '"') { i = scanQuoted(src, i, c); prevTok = ''; prevCh = c; atStmt = false; continue; }
    if (c === '`') {
      const r = scanTemplateChunk(src, i + 1, depth, tplStack);
      i = r.i; depth = r.depth; prevTok = ''; prevCh = r.opened ? '{' : '`'; atStmt = false; continue;
    }
    if (c === '/' && ((prevCh === '' && prevTok === '') || REGEX_PREV_CH.has(prevCh) || REGEX_PREV_KW.has(prevTok))) {
      i = scanRegex(src, i); prevTok = ''; prevCh = '/'; atStmt = false; continue;
    }
    if (c === '}' && tplStack.length > 0 && depth - 1 === tplStack[tplStack.length - 1]) {
      tplStack.pop();
      const r = scanTemplateChunk(src, i + 1, depth - 1, tplStack);
      i = r.i; depth = r.depth; prevTok = ''; prevCh = r.opened ? '{' : '`'; atStmt = false; continue;
    }
    if (c === '{') { depth += 1; prevTok = ''; prevCh = '{'; atStmt = false; i += 1; continue; }
    if (c === '}') { depth = Math.max(0, depth - 1); prevTok = ''; prevCh = '}'; atStmt = depth === 0; i += 1; continue; }
    if (c === ';') { prevTok = ''; prevCh = ';'; if (depth === 0) atStmt = true; i += 1; continue; }
    if (c === '\n') { if (depth === 0 && !NON_STMT_PREV.has(prevCh)) atStmt = true; i += 1; continue; }
    if (c === ' ' || c === '\t' || c === '\r') { i += 1; continue; }

    if (isIdStart(c)) {
      const start = i;
      for (i += 1; i < n && isIdPart(src[i]); i += 1) {}
      const word = src.slice(start, i);
      const after = skipWs(src, i);
      if (word === 'import' && prevCh !== '.' && (src[after] === '(' || src[after] === '.')) fail(start);
      if (depth === 0 && atStmt && (word === 'import' || word === 'export')) {
        if (word === 'import') {
          if (src[after] !== '{') fail(start);
          const close = src.indexOf('}', after + 1);
          const from = close === -1 ? null : parseFrom(src, close + 1, moduleId);
          if (!from) fail(start);
          const depId = resolveDep(from.specifier);
          deps.push(depId);
          const names = parseNamed(src.slice(after + 1, close), moduleId)
            .map((s) => (s.imported === s.local ? s.local : `${s.imported}: ${s.local}`)).join(', ');
          out += `${src.slice(lastEmit, start)}const { ${names} } = __devLeadRequire(${JSON.stringify(depId)});`;
          lastEmit = i = from.end; prevTok = ''; prevCh = ';'; atStmt = true; continue;
        }
        if (src[after] === '{') {
          const close = src.indexOf('}', after + 1);
          if (close === -1) fail(start);
          const specs = parseNamed(src.slice(after + 1, close), moduleId);
          const from = parseFrom(src, close + 1, moduleId);
          out += src.slice(lastEmit, start);
          if (from) {
            const depId = resolveDep(from.specifier);
            deps.push(depId);
            out += `{ const __re = __devLeadRequire(${JSON.stringify(depId)}); ${specs.map((s) => `exports.${s.local} = __re.${s.imported};`).join(' ')} }`;
            lastEmit = i = from.end;
          } else {
            let end = skipWs(src, close + 1);
            if (src[end] === ';') end += 1;
            for (const s of specs) valExports.push({ exported: s.local, local: s.imported });
            lastEmit = i = end;
          }
          prevTok = ''; prevCh = ';'; atStmt = true; continue;
        }
        const tail = src.slice(after);
        const fnM = /^(async\s+)?function\s+([A-Za-z_$][\w$]*)\b/.exec(tail);
        if (fnM) { fnExports.push(fnM[2]); out += src.slice(lastEmit, start); lastEmit = i = after; prevTok = ''; prevCh = ''; atStmt = false; continue; }
        const varM = /^(const|let|var)\s+([A-Za-z_$][\w$]*)\s*=/.exec(tail);
        if (varM) { valExports.push({ exported: varM[2], local: varM[2] }); out += src.slice(lastEmit, start); lastEmit = i = after; prevTok = ''; prevCh = ''; atStmt = false; continue; }
        fail(start);
      }
      prevTok = word; prevCh = ''; atStmt = false; continue;
    }
    prevTok = ''; prevCh = c; atStmt = false; i += 1;
  }

  out += src.slice(lastEmit);
  const trailer = [...fnExports.map((k) => `exports.${k} = ${k};`), ...valExports.map((x) => `exports.${x.exported} = ${x.local};`)].join('\n');
  return { code: trailer ? `${out}\n${trailer}\n` : out, deps };
}

export function buildClientBundle(panelDir, { entry = 'app.js' } = {}) {
  const visited = new Set(), ordered = [], files = [];
  function visit(moduleId) {
    if (visited.has(moduleId)) return;
    visited.add(moduleId);
    const full = resolve(panelDir, moduleId), st = statSync(full);
    files.push({ path: full, mtimeMs: st.mtimeMs, size: st.size });
    const transformed = transformEsmModule(readFileSync(full, 'utf-8'), moduleId, (spec) => resolveDepId(panelDir, moduleId, spec));
    for (const dep of transformed.deps) visit(dep);
    ordered.push({ id: moduleId, code: transformed.code });
  }
  visit(entry);
  const header = [
    "(function () {\n  'use strict';",
    '  var __modules = Object.create(null), __cache = Object.create(null);',
    '  function __devLeadRequire(id) {',
    '    if (Object.prototype.hasOwnProperty.call(__cache, id)) return __cache[id].exports;',
    "    if (!__modules[id]) throw new Error('Missing bundled module: ' + id);",
    '    var mod = { exports: {} }; __cache[id] = mod; __modules[id](mod.exports, __devLeadRequire); return mod.exports;\n  }',
  ];
  const body = ordered.map((m) => `  __modules[${JSON.stringify(m.id)}] = function (exports, __devLeadRequire) {\n${m.code}\n  };`);
  return { code: [...header, ...body, `  __devLeadRequire(${JSON.stringify(entry)});\n})();\n`].join('\n'), files, moduleIds: ordered.map((m) => m.id) };
}

export function createClientBundler(panelDir, { entry = 'app.js' } = {}) {
  let cached = null;
  const isFresh = () => Boolean(cached) && cached.files.every((f) => {
    try { const st = statSync(f.path); return st.mtimeMs === f.mtimeMs && st.size === f.size; } catch { return false; }
  });
  return {
    getBundle() { if (!isFresh()) cached = buildClientBundle(panelDir, { entry }); return cached.code; },
    invalidate() { cached = null; },
  };
}
