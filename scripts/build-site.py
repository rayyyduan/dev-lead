#!/usr/bin/env python3
"""Zero-dependency dual-page static site compiler for dev-lead (Python stdlib)."""

from __future__ import annotations

import argparse, html, json, math, re, shutil, sys
from collections import namedtuple
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CHAPTER_RE = re.compile(r"^(\d{2})-(.+)\.md$")
FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*([^\s`~]*).*$")
HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+[ \t]*)?$")
HR_RE = re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
BQ_RE = re.compile(r"^ {0,3}>[ \t]?(.*)$")
CALLOUT_RE = re.compile(r"^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\][ \t]*$", re.I)
UL_RE, OL_RE = re.compile(r"^( *)([-*+])[ \t]+(.*)$"), re.compile(r"^( *)(\d+)\.[ \t]+(.*)$")
TASK_RE, DELIM_RE = re.compile(r"^\[( |x|X)\][ \t]+(.*)$"), re.compile(r"^:?-{2,}:?$")
CODE_SPAN_RE = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)", re.S)
ESC_PUNCT_RE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!|>~])")
AUTOLINK_RE = re.compile(r"<(https?://[^\s<>]+)>", re.I)
BLOCK_TAG_RE = re.compile(r"</?(?:p|div|li|ul|ol|blockquote|pre|tr|td|th|table|thead|tbody|h[1-6]|hr|br)\b[^>]*>", re.I)
CALLOUT_LABELS = {"note": "说明", "tip": "提示", "important": "重要", "warning": "注意", "caution": "警示"}
EMPH_RULES = (
    (r"\*\*\*([^\s*](?:[^*]*?[^\s*])?)\*\*\*", r"<strong><em>\1</em></strong>"),
    (r"(?<![\w\x00])___([^\s_](?:[^_]*?[^\s_])?)___(?![\w\x00])", r"<strong><em>\1</em></strong>"),
    (r"\*\*([^\s*](?:[^*]*?[^\s*])?)\*\*", r"<strong>\1</strong>"),
    (r"(?<![\w\x00])__([^\s_](?:[^_]*?[^\s_])?)__(?![\w\x00])", r"<strong>\1</strong>"),
    (r"\*([^\s*](?:[^*]*?[^\s*])?)\*", r"<em>\1</em>"),
    (r"(?<![\w\x00])_([^\s_](?:[^_]*?[^\s_])?)_(?![\w\x00])", r"<em>\1</em>"),
    (r"~~([^\s~](?:[^~]*?[^\s~])?)~~", r"<del>\1</del>"),
)
HeadingItem = namedtuple("HeadingItem", "id level text")


@dataclass
class ChapterData:
    filename: str; number: str; slug: str; title: str; title_html: str; lead: str; lead_html: str
    body_html: str; headings: list[HeadingItem]; all_anchor_ids: list[str]; search_segments: list[dict[str, Any]]; reading_minutes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "filename": self.filename, "number": self.number, "slug": self.slug, "title": self.title,
            "titleHtml": self.title_html, "lead": self.lead, "leadHtml": self.lead_html, "bodyHtml": self.body_html,
            "headings": [{"id": h.id, "level": h.level, "text": h.text} for h in self.headings],
            "allAnchorIds": self.all_anchor_ids, "readingMinutes": self.reading_minutes,
        }


def esc(s: str) -> str: return html.escape(s, quote=True)
def slugify(text: str) -> str: return re.sub(r"-{2,}", "-", re.sub(r"[^\w\u4e00-\u9fff\u3400-\u4dbf-]+", "-", text.strip().lower(), flags=re.U).replace("_", "-")).strip("-") or "section"
def strip_html_to_plain(rendered_html: str) -> str: return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", BLOCK_TAG_RE.sub(" ", rendered_html)))).strip()


def sanitize_url(raw_url: str) -> tuple[str | None, bool]:
    cleaned = raw_url.strip()
    inspect = re.sub(r"[\x00-\x20\x7f]+", "", html.unescape(cleaned)) if cleaned else ""
    if not inspect or inspect.startswith("//"): return None, False
    safe = re.sub(r"[\x00-\x1f\x7f]", "", cleaned)
    if inspect.startswith("#"): return safe, False
    m = re.match(r"^([a-zA-Z][a-zA-Z0-9+.-]*):", re.split(r"[/?#]", inspect, maxsplit=1)[0])
    return ((safe, True) if m.group(1).lower() in ("http", "https") else (None, False)) if m else (safe, False)


def _alloc_id(base: str, used: set[str]) -> str:
    cand, n = base, 2
    while cand in used: cand, n = f"{base}-{n}", n + 1
    used.add(cand)
    return cand


def _rewrite_url(url: str, local_map: dict[str, str], file_map: dict[str, str]) -> str:
    if url.startswith("#"):
        t = local_map.get(url[1:]) or local_map.get(slugify(url[1:]))
        return f"#{t}" if t else url
    path_part, sep, frag = url.partition("#")
    norm = path_part[2:] if path_part.startswith("./") else path_part
    if "/" not in norm and norm in file_map:
        return f"#{file_map[norm]}--{slugify(frag)}" if sep and frag else f"#{file_map[norm]}"
    return url


def _find_balanced(text: str, start: int, o_ch: str, c_ch: str) -> int:
    depth, i, n = 0, start, len(text)
    while i < n:
        if text[i] == "\\" and i + 1 < n: i += 2; continue
        depth += 1 if text[i] == o_ch else (-1 if text[i] == c_ch else 0)
        if depth == 0: return i
        i += 1
    return -1


def render_inline(text: str, *, local_heading_map: dict[str, str] | None = None, chapter_file_map: dict[str, str] | None = None) -> str:
    local_map, file_map, tokens = local_heading_map or {}, chapter_file_map or {}, []

    def stash(frag: str) -> str:
        tokens.append(frag)
        return f"\x00T{len(tokens) - 1}\x00"

    def _code(m: re.Match[str]) -> str:
        c = m.group(2)
        c = c[1:-1] if len(c) >= 2 and c.startswith(" ") and c.endswith(" ") and c.strip(" ") else c
        return stash(f"<code>{esc(c)}</code>")

    work = ESC_PUNCT_RE.sub(lambda m: stash(esc(m.group(1))), CODE_SPAN_RE.sub(_code, text).replace("\\\n", stash("<br>\n")))
    out, i, n = [], 0, len(work)
    while i < n:
        ch = work[i]
        is_img = ch == "!" and i + 1 < n and work[i + 1] == "["
        if is_img or ch == "[":
            bs = i + 1 if is_img else i
            be = _find_balanced(work, bs, "[", "]")
            pe = _find_balanced(work, be + 1, "(", ")") if be != -1 and be + 1 < n and work[be + 1] == "(" else -1
            if pe != -1:
                lbl_raw, dest = work[bs + 1 : be], work[be + 2 : pe].strip()
                if dest.startswith("<") and ">" in dest:
                    raw_u, _, rest = dest[1:].partition(">")
                    r = rest.strip()
                    title = r[1:-1] if len(r) >= 2 and r[0] == r[-1] and r[0] in "\"'" else None
                else:
                    tm = re.match(r'^(\S+)(?:\s+("([^"]*)"|\'([^\']*)\'))?\s*$', dest)
                    raw_u = tm.group(1) if tm else dest
                    title = (tm.group(3) if tm.group(3) is not None else tm.group(4)) if tm else None
                safe_u, is_ext = sanitize_url(raw_u)
                ta = f' title="{esc(title)}"' if title else ""
                if is_img:
                    out.append(stash(f'<img src="{esc(safe_u)}" alt="{esc(lbl_raw)}"{ta} loading="lazy">' if safe_u else esc(lbl_raw)))
                else:
                    lbl = render_inline(lbl_raw, local_heading_map=local_map, chapter_file_map=file_map)
                    ext = ' target="_blank" rel="noopener noreferrer"' if is_ext else ""
                    out.append(stash(f'<a href="{esc(_rewrite_url(safe_u, local_map, file_map))}"{ta}{ext}>{lbl}</a>' if safe_u else lbl))
                i = pe + 1
                continue
        out.append(ch)
        i += 1
    stage = AUTOLINK_RE.sub(lambda m: stash(f'<a href="{esc(m.group(1))}" target="_blank" rel="noopener noreferrer">{esc(m.group(1))}</a>') if sanitize_url(m.group(1))[0] else m.group(0), "".join(out))
    stage = re.sub(r" {2,}\n", "<br>\n", esc(stage))
    for pat, rep in EMPH_RULES:
        stage = re.sub(pat, rep, stage)
    while "\x00T" in stage:
        nxt = re.sub(r"\x00T(\d+)\x00", lambda m: tokens[int(m.group(1))], stage)
        if nxt == stage: break
        stage = nxt
    return stage


def _split_row(line: str) -> list[str]:
    s = line.strip().removeprefix("|")
    s = s[:-1] if s.endswith("|") and not s.endswith("\\|") else s
    cells, buf, i, n, ticks = [], [], 0, len(s), 0
    while i < n:
        ch = s[i]
        if ch == "\\" and i + 1 < n and s[i + 1] == "|" and not ticks: buf.append("|"); i += 2
        elif ch == "`":
            end = i
            while end < n and s[end] == "`": end += 1
            ticks = 0 if ticks == end - i else (end - i if not ticks else ticks)
            buf.append(s[i:end]); i = end
        elif ch == "|" and not ticks: cells.append("".join(buf).strip()); buf, i = [], i + 1
        else: buf.append(ch); i += 1
    cells.append("".join(buf).strip())
    return cells


def _table_aligns(line: str) -> list[str | None] | None:
    if "|" not in line: return None
    cells = [c.strip() for c in _split_row(line)]
    if not cells or not all(DELIM_RE.match(t) for t in cells): return None
    return ["center" if t[0] == ":" and t[-1] == ":" else ("right" if t[-1] == ":" else ("left" if t[0] == ":" else None)) for t in cells]


def _is_table(lines: list[str], idx: int) -> bool:
    al = _table_aligns(lines[idx + 1]) if idx + 1 < len(lines) and "|" in lines[idx] else None
    return al is not None and len(_split_row(lines[idx])) == len(al)


def _is_starter(lines: list[str], idx: int) -> bool:
    ln = lines[idx]
    return not ln.strip() or bool(FENCE_RE.match(ln) or HEADING_RE.match(ln) or HR_RE.match(ln) or BQ_RE.match(ln) or UL_RE.match(ln) or OL_RE.match(ln)) or _is_table(lines, idx)


def _prescan_headings(lines: list[str], slug: str, used: set[str]) -> tuple[dict[int, str], dict[str, str]]:
    line_ids, local_map, f_ch, f_len = {}, {}, "", 0
    for idx, ln in enumerate(lines):
        if f_ch:
            if re.match(rf"^ {{0,3}}{re.escape(f_ch)}{{{f_len},}}[ \t]*$", ln): f_ch, f_len = "", 0
            continue
        fm = FENCE_RE.match(ln)
        if fm: f_ch, f_len = fm.group(1)[0], len(fm.group(1)); continue
        hm = HEADING_RE.match(ln)
        if hm and len(hm.group(1)) >= 2:
            plain = strip_html_to_plain(render_inline(hm.group(2).strip()))
            hs = slugify(plain)
            aid = _alloc_id(f"{slug}--{hs}" if slug else hs, used)
            line_ids[idx] = aid; local_map.setdefault(hs, aid); local_map.setdefault(plain, aid)
    return line_ids, local_map


def render_markdown(
    markdown_text: str, *, chapter_slug: str = "", chapter_number: str = "", chapter_title_fallback: str = "",
    used_ids: set[str] | None = None, chapter_file_map: dict[str, str] | None = None, extract_chapter_header: bool = False,
) -> dict[str, Any]:
    used, file_map = (used_ids if used_ids is not None else set()), chapter_file_map or {}
    lines = markdown_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    line_ids, local_map = _prescan_headings(lines, chapter_slug, used)
    headings, all_anchors, segments = [], [], []
    title_plain, title_html, lead_plain, lead_html, got_h1 = chapter_title_fallback, esc(chapter_title_fallback), "", "", False

    def inl(raw: str) -> str:
        return render_inline(raw, local_heading_map=local_map, chapter_file_map=file_map)

    def new_seg(sid: str, heading: str, lvl: int) -> None:
        segments.append({"chapterSlug": chapter_slug, "chapterNumber": chapter_number, "chapterTitle": title_plain, "sectionId": sid, "heading": heading, "headingLevel": lvl, "chunks": []})

    def rec(plain: str) -> None:
        if not plain: return
        if not segments: new_seg(chapter_slug or "top", title_plain or "概述", 1)
        segments[-1]["chunks"].append(plain)

    def next_nb(src: list[str], idx: int) -> int:
        while idx < len(src) and not src[idx].strip(): idx += 1
        return idx

    def parse_list(src: list[str], start: int) -> tuple[str, int]:
        is_ul = bool(UL_RE.match(src[start]))
        pat = UL_RE if is_ul else OL_RE
        m0 = pat.match(src[start]); assert m0 is not None
        tag, base = ("ul" if is_ul else "ol"), len(m0.group(1))
        s_attr = f' start="{int(m0.group(2))}"' if (not is_ul and int(m0.group(2)) != 1) else ""
        items, i, n = [], start, len(src)
        while i < n:
            if not src[i].strip():
                pk = next_nb(src, i + 1)
                mn = pat.match(src[pk]) if pk < n else None
                if mn and len(mn.group(1)) == base: i = pk; continue
                break
            mc = pat.match(src[i])
            if not mc or len(mc.group(1)) != base: break
            first, i, cont = mc.group(3), i + 1, []
            while i < n:
                if not src[i].strip():
                    pk = next_nb(src, i + 1)
                    if pk < n and (len(src[pk]) - len(src[pk].lstrip(" "))) > base: cont.append(""); i += 1; continue
                    break
                if (len(src[i]) - len(src[i].lstrip(" "))) > base: cont.append(src[i])
                elif _is_starter(src, i): break
                else: cont.append(src[i].strip())
                i += 1
            parts, nested, j = [first], [], 0
            while j < len(cont):
                cl = cont[j]
                if not cl.strip(): j += 1
                elif UL_RE.match(cl) or OL_RE.match(cl): sub, j = parse_list(cont, j); nested.append(sub)
                elif FENCE_RE.match(cl.lstrip(" ")):
                    sub, cons = parse_blocks([x[min(len(x) - len(x.lstrip(" ")), base + 2):] for x in cont[j:]], top=False, offset=-1)
                    nested.append(sub); j += cons
                else: parts.append(cl.strip()); j += 1
            joined = "\n".join(parts)
            tm = TASK_RE.match(joined)
            cls_a, pref = (' class="task-item"', f'<span class="task-box{" checked" if tm.group(1).lower() == "x" else ""}" aria-hidden="true"></span>') if tm else ("", "")
            rend = inl(tm.group(2) if tm else joined)
            rec(strip_html_to_plain(rend))
            items.append(f"<li{cls_a}>{pref}{rend}{''.join(nested)}</li>")
        return f"<{tag}{s_attr}>{''.join(items)}</{tag}>", i

    def parse_blocks(src: list[str], *, top: bool, offset: int = 0) -> tuple[str, int]:
        nonlocal title_plain, title_html, lead_plain, lead_html, got_h1
        blocks, i, n = [], 0, len(src)
        while i < n:
            ln = src[i]
            if not ln.strip(): i += 1; continue
            fm = FENCE_RE.match(ln)
            if fm:
                fence, lang, code, i = fm.group(1), re.sub(r"[^A-Za-z0-9_+#.-]+", "", (fm.group(2) or "").strip().lower()) or "text", [], i + 1
                cre = re.compile(rf"^ {{0,3}}{re.escape(fence[0])}{{{len(fence)},}}[ \t]*$")
                while i < n and not cre.match(src[i]): code.append(src[i]); i += 1
                i += 1 if i < n else 0; el = esc(lang)
                blocks.append(f'<div class="code-block" data-lang="{el}"><div class="code-header"><span class="code-lang">{el}</span><button type="button" class="copy-btn" data-copy-code aria-label="复制代码"><span class="copy-label">复制</span></button></div><pre><code class="language-{el}">{esc(chr(10).join(code))}</code></pre></div>')
                rec("\n".join(code)); continue
            hm = HEADING_RE.match(ln)
            if hm:
                lvl, rend = len(hm.group(1)), inl(hm.group(2).strip())
                plain = strip_html_to_plain(rend)
                if top and lvl == 1 and extract_chapter_header and not got_h1:
                    got_h1, title_plain, title_html = True, plain or title_plain, rend or title_html
                    if not segments: new_seg(chapter_slug or "top", title_plain, 1)
                    else: segments[0]["chapterTitle"] = segments[0]["heading"] = title_plain
                    i = next_nb(src, i + 1)
                    if i < n and BQ_RE.match(src[i]):
                        ql, qi = [], i
                        while qi < n and BQ_RE.match(src[qi]): ql.append(BQ_RE.match(src[qi]).group(1)); qi += 1
                        if ql and not CALLOUT_RE.match(ql[0].strip()):
                            lead_html, _ = parse_blocks(ql, top=False, offset=-1); lead_plain, i = strip_html_to_plain(lead_html), qi
                    continue
                if lvl == 1: blocks.append(f"<h1>{rend}</h1>"); rec(plain)
                else:
                    aid = line_ids.get(offset + i if offset >= 0 else -1) or _alloc_id(f"{chapter_slug}--{slugify(plain)}" if chapter_slug else slugify(plain), used)
                    all_anchors.append(aid)
                    if top and lvl in (2, 3):
                        headings.append(HeadingItem(aid, lvl, plain)); new_seg(aid, plain, lvl)
                        blocks.append(f'<h{lvl} id="{esc(aid)}">{rend}<a class="heading-anchor" href="#{esc(aid)}" aria-label="定位到此小节">#</a></h{lvl}>')
                    else: blocks.append(f'<h{lvl} id="{esc(aid)}">{rend}</h{lvl}>'); rec(plain)
                i += 1; continue
            if HR_RE.match(ln): blocks.append("<hr>"); i += 1; continue
            if BQ_RE.match(ln):
                ql = []
                while i < n:
                    bm = BQ_RE.match(src[i])
                    if bm: ql.append(bm.group(1))
                    elif src[i].strip() and not _is_starter(src, i): ql.append(src[i].strip())
                    else: break
                    i += 1
                cm = CALLOUT_RE.match(ql[0].strip()) if ql else None
                kind = cm.group(1).lower() if cm else None
                inner, _ = parse_blocks(ql[1:] if kind else ql, top=False, offset=-1)
                blocks.append(f'<blockquote class="callout callout-{kind}"><p class="callout-title">{esc(CALLOUT_LABELS[kind])}</p>{inner}</blockquote>' if kind else f"<blockquote>{inner}</blockquote>")
                continue
            if _is_table(src, i):
                hdrs, aligns, i, rows = _split_row(src[i]), _table_aligns(src[i + 1]) or [], i + 2, []
                while i < n and src[i].strip() and "|" in src[i] and not (FENCE_RE.match(src[i]) or HEADING_RE.match(src[i]) or HR_RE.match(src[i])):
                    rows.append(_split_row(src[i])); i += 1
                def _cell(tag: str, val: str, col: int) -> str:
                    r = inl(val); rec(strip_html_to_plain(r))
                    al = aligns[col] if col < len(aligns) else None
                    return f'<{tag}{f" style=\"text-align:{al}\"" if al else ""}>{r}</{tag}>'
                ths = "".join(_cell("th", v, c) for c, v in enumerate(hdrs))
                trs = "".join("<tr>" + "".join(_cell("td", row[c] if c < len(row) else "", c) for c in range(len(hdrs))) + "</tr>" for row in rows)
                blocks.append(f'<div class="table-wrap"><table><thead><tr>{ths}</tr></thead><tbody>{trs}</tbody></table></div>')
                continue
            if UL_RE.match(ln) or OL_RE.match(ln): lh, i = parse_list(src, i); blocks.append(lh); continue
            pl, i = [ln], i + 1
            while i < n and not _is_starter(src, i): pl.append(src[i]); i += 1
            rp = inl("\n".join(pl)); rec(strip_html_to_plain(rp)); blocks.append(f"<p>{rp}</p>")
        return "\n".join(blocks), i

    body_html, _ = parse_blocks(lines, top=True, offset=0)
    out_segs = [{**{k: v for k, v in s.items() if k != "chunks"}, "chapterTitle": title_plain, "text": re.sub(r"\s+", " ", " ".join(s["chunks"])).strip()} for s in segments if s["heading"] or s["chunks"]]
    return {"title": title_plain, "title_html": title_html, "lead": lead_plain, "lead_html": lead_html, "html": body_html, "headings": headings, "all_anchor_ids": all_anchors, "search_segments": out_segs}


def read_plugin_metadata(plugin_json: Path) -> dict[str, str]:
    if not plugin_json.is_file(): raise FileNotFoundError(f"Plugin manifest not found: {plugin_json}")
    data = json.loads(plugin_json.read_text(encoding="utf-8"))
    ver = data.get("version")
    if not isinstance(ver, str) or not ver.strip(): raise ValueError(f"Missing non-empty 'version' string in {plugin_json}")
    repo = data.get("repository") if isinstance(data.get("repository"), str) and data.get("repository", "").strip() else "https://github.com/rayyyduan/dev-lead"
    desc = data.get("description") if isinstance(data.get("description"), str) and data.get("description", "").strip() else "dev-lead multi-harness Dev Lead workflow."
    return {"version": ver.strip(), "repo_url": repo.strip().rstrip("/"), "description": desc.strip()}


def load_chapters(docs_dir: Path) -> list[ChapterData]:
    files = sorted(p for p in docs_dir.iterdir() if p.is_file() and p.name.lower() != "readme.md" and CHAPTER_RE.match(p.name)) if docs_dir.is_dir() else []
    if not files: raise FileNotFoundError(f"No numbered chapter files matching '[0-9][0-9]-*.md' found in: {docs_dir}")
    used, entries, file_map = {"top", "manual", "article-main", "article-root"}, [], {}
    for p in files:
        m = CHAPTER_RE.match(p.name); assert m is not None
        slug = _alloc_id(slugify(p.stem), used)
        entries.append((p, m.group(1), m.group(2).replace("-", " ").replace("_", " ").strip(), slug))
        file_map[p.name] = slug
    chapters: list[ChapterData] = []
    for p, num, fb, slug in entries:
        parsed = render_markdown(p.read_text(encoding="utf-8"), chapter_slug=slug, chapter_number=num, chapter_title_fallback=fb, used_ids=used, chapter_file_map=file_map, extract_chapter_header=True)
        plain = " ".join([parsed["title"], parsed["lead"]] + [s.get("text", "") for s in parsed["search_segments"]])
        mins = max(1, math.ceil(len(re.findall(r"[\u4e00-\u9fff\u3400-\u4dbf]", plain)) / 380.0 + len(re.findall(r"[A-Za-z0-9_]+", plain)) / 220.0))
        chapters.append(ChapterData(p.name, num, slug, parsed["title"], parsed["title_html"], parsed["lead"], parsed["lead_html"], parsed["html"], parsed["headings"], parsed["all_anchor_ids"], parsed["search_segments"], mins))
    return chapters


def serialize_json_for_script(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/").replace("<!--", "\\u003c!--").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _fill(tpl: str, mapping: dict[str, str]) -> str:
    return re.sub(r"\{\{[A-Z0-9_]+\}\}", lambda m: mapping.get(m.group(0), m.group(0)), tpl)


def _render_docs_page(chapters: list[ChapterData], meta: dict[str, str], src_dir: Path) -> tuple[str, int]:
    ch0 = chapters[0]
    nav = "\n".join(f'      <li><a class="chapter-link{" active" if c.slug == ch0.slug else ""}" href="#{esc(c.slug)}" data-chapter-link="{esc(c.slug)}"{" aria-current=\"page\"" if c.slug == ch0.slug else ""}><span class="chapter-num">{esc(c.number)}</span><span class="chapter-label">{esc(c.title)}</span></a></li>' for c in chapters)
    toc = '<ul class="toc-list">' + "".join(f'<li><a class="toc-link{" level-3" if h.level == 3 else ""}{" active" if idx == 0 else ""}" href="#{esc(h.id)}" data-toc-id="{esc(h.id)}">{esc(h.text)}</a></li>' for idx, h in enumerate(ch0.headings)) + "</ul>" if ch0.headings else '<p class="toc-empty">本章无二级小节</p>'
    itoc = f'<details class="inline-toc"><summary>本页目录（{len(ch0.headings)} 节）</summary><ul class="inline-toc-list">' + "".join(f'<li><a class="inline-toc-link{" level-3" if h.level == 3 else ""}" href="#{esc(h.id)}">{esc(h.text)}</a></li>' for h in ch0.headings) + "</ul></details>" if ch0.headings else ""
    pager = f'<nav class="chapter-pager" aria-label="章节翻页"><a class="pager-link pager-next" href="#{esc(chapters[1].slug)}" data-chapter-link="{esc(chapters[1].slug)}"><span class="pager-dir">下一章 →</span><span class="pager-title">{esc(chapters[1].number + " · " + chapters[1].title)}</span></a></nav>' if len(chapters) > 1 else ""
    art = f'<article class="chapter-article" data-chapter="{esc(ch0.slug)}"><header class="chapter-header"><div class="chapter-meta"><span>第 {esc(ch0.number)} 章 / 共 {len(chapters)} 章</span><span class="chapter-meta-sep">·</span><span>约 {ch0.reading_minutes} 分钟阅读</span></div><h1 class="chapter-title" id="{esc(ch0.slug)}">{ch0.title_html}</h1>{f"<div class=\"chapter-lead\">{ch0.lead_html}</div>" if ch0.lead_html else ""}</header>{itoc}<div class="prose">{ch0.body_html}</div>{pager}</article>'
    sidx = [seg for ch in chapters for seg in ch.search_segments]
    css = (src_dir / "shared.css").read_text(encoding="utf-8") + "\n" + (src_dir / "docs.css").read_text(encoding="utf-8")
    return _fill((src_dir / "docs.html").read_text(encoding="utf-8"), {
        "{{VERSION}}": esc(meta["version"]), "{{SITE_DESCRIPTION}}": esc(f"dev-lead v{meta['version']} 产品说明书 — {meta['description']}"),
        "{{REPO_URL}}": esc(meta["repo_url"]), "{{CHAPTER_COUNT}}": str(len(chapters)),
        "{{INITIAL_NAV_HTML}}": nav, "{{INITIAL_ARTICLE_HTML}}": art, "{{INITIAL_TOC_HTML}}": toc,
        "{{INLINE_CSS}}": css, "{{INLINE_JS}}": (src_dir / "docs.js").read_text(encoding="utf-8"),
        "{{SITE_DATA_JSON}}": serialize_json_for_script({"version": meta["version"], "repoUrl": meta["repo_url"], "chapters": [c.to_dict() for c in chapters], "searchIndex": sidx}),
    }), len(sidx)


def _render_landing_page(chapters: list[ChapterData], meta: dict[str, str], src_dir: Path) -> str:
    links = "\n".join(f'            <a class="manual-chapter-link" href="docs.html#{esc(c.slug)}"><span class="manual-ch-num">{esc(c.number)}</span><span class="manual-ch-title">{esc(c.title)}</span></a>' for c in chapters)
    css = (src_dir / "shared.css").read_text(encoding="utf-8") + "\n" + (src_dir / "landing.css").read_text(encoding="utf-8")
    return _fill((src_dir / "landing.html").read_text(encoding="utf-8"), {
        "{{VERSION}}": esc(meta["version"]), "{{SITE_DESCRIPTION}}": esc(f"dev-lead v{meta['version']} — {meta['description']}"),
        "{{REPO_URL}}": esc(meta["repo_url"]), "{{CHAPTER_COUNT}}": str(len(chapters)),
        "{{LANDING_CHAPTERS_HTML}}": links, "{{INLINE_CSS}}": css, "{{INLINE_JS}}": (src_dir / "landing.js").read_text(encoding="utf-8"),
        "{{LANDING_META_JSON}}": serialize_json_for_script({"version": meta["version"], "repoUrl": meta["repo_url"], "chapterCount": len(chapters)}),
    })


def build_site(*, docs_dir: Path, out_dir: Path | None = None, out_path: Path | None = None, src_dir: Path, plugin_json_path: Path) -> dict[str, Any]:
    meta, chapters = read_plugin_metadata(plugin_json_path), load_chapters(docs_dir)
    docs_html, scount = _render_docs_page(chapters, meta, src_dir)
    if out_path is not None and out_dir is None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(docs_html, encoding="utf-8")
        return {"version": meta["version"], "chapters": len(chapters), "search_entries": scount, "out_path": str(out_path), "bytes": len(docs_html.encode("utf-8"))}
    target = out_dir or (Path(__file__).resolve().parent.parent / "site" / "dist")
    landing_html = _render_landing_page(chapters, meta, src_dir)
    target.mkdir(parents=True, exist_ok=True)
    (target / "index.html").write_text(landing_html, encoding="utf-8")
    (target / "docs.html").write_text(docs_html, encoding="utf-8")
    (target / ".nojekyll").write_text("", encoding="utf-8")
    assets_src, assets_dst = src_dir / "assets", target / "assets"
    if assets_dst.exists(): shutil.rmtree(assets_dst)
    if assets_src.is_dir(): shutil.copytree(assets_src, assets_dst)
    return {"version": meta["version"], "chapters": len(chapters), "search_entries": scount, "out_dir": str(target), "index_bytes": len(landing_html.encode("utf-8")), "docs_bytes": len(docs_html.encode("utf-8"))}


def main(argv: list[str] | None = None) -> int:
    [s.reconfigure(encoding="utf-8", errors="replace") for s in (sys.stdout, sys.stderr) if hasattr(s, "reconfigure")]
    repo = Path(__file__).resolve().parent.parent
    p = argparse.ArgumentParser(description="Build dev-lead product website (index.html) and manual reader (docs.html).")
    p.add_argument("--docs-dir", type=Path, default=repo / "docs" / "manual")
    p.add_argument("--out-dir", type=Path, default=None, help="Output dir for index.html, docs.html, and .nojekyll (default: site/dist)")
    p.add_argument("--out", type=Path, default=None, help="Legacy single-file manual HTML output path")
    p.add_argument("--src-dir", type=Path, default=repo / "site" / "src")
    p.add_argument("--plugin-json", type=Path, default=repo / "plugins" / "dev-lead-panel" / "plugin.json")
    args = p.parse_args(argv)
    try:
        res = build_site(docs_dir=args.docs_dir, out_dir=args.out_dir, out_path=args.out, src_dir=args.src_dir, plugin_json_path=args.plugin_json)
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if "out_dir" in res:
        print(f"Built dev-lead site v{res['version']}: {res['chapters']} chapter(s), {res['search_entries']} search segment(s) -> {res['out_dir']}/index.html ({res['index_bytes']/1024:.1f} KiB) + docs.html ({res['docs_bytes']/1024:.1f} KiB)")
    else:
        print(f"Built dev-lead manual v{res['version']}: {res['chapters']} chapter(s), {res['search_entries']} search segment(s) -> {res['out_path']} ({res['bytes']/1024:.1f} KiB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
