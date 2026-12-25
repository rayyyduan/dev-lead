#!/usr/bin/env python3
"""Zero-dependency static product manual site generator for dev-lead.

Compiles docs/manual/[0-9][0-9]-*.md (SSOT) and plugins/dev-lead-panel/plugin.json
(version SSOT) together with site/src/{template.html,styles.css,app.js} into a
single, self-contained, offline-ready HTML file with zero external CDN assets.
"""

from __future__ import annotations

import argparse
import html
import json
import math
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CHAPTER_FILE_RE = re.compile(r"^(\d{2})-(.+)\.md$")
FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*([^\s`~]*).*$")
HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+[ \t]*)?$")
HR_RE = re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
BLOCKQUOTE_RE = re.compile(r"^ {0,3}>[ \t]?(.*)$")
CALLOUT_RE = re.compile(r"^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\][ \t]*$", re.IGNORECASE)
UL_ITEM_RE = re.compile(r"^( *)([-*+])[ \t]+(.*)$")
OL_ITEM_RE = re.compile(r"^( *)(\d+)\.[ \t]+(.*)$")
TASK_PREFIX_RE = re.compile(r"^\[( |x|X)\][ \t]+(.*)$")
TABLE_DELIM_CELL_RE = re.compile(r"^:?-{2,}:?$")

CONTROL_AND_WS_RE = re.compile(r"[\x00-\x20\x7f]+")
CONTROL_ONLY_RE = re.compile(r"[\x00-\x1f\x7f]")
SCHEME_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*):")
AUTOLINK_RE = re.compile(r"<(https?://[^\s<>]+)>", re.IGNORECASE)
ESCAPABLE_PUNCT = set("\\`*_{}[]()#+-.!|>~")
HTML_TAG_RE = re.compile(r"<[^>]+>")
CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
LATIN_WORD_RE = re.compile(r"[A-Za-z0-9_]+")
TEMPLATE_TOKEN_RE = re.compile(r"\{\{[A-Z0-9_]+\}\}")

CALLOUT_LABELS: dict[str, str] = {
    "note": "说明",
    "tip": "提示",
    "important": "重要",
    "warning": "注意",
    "caution": "警示",
}


@dataclass
class HeadingItem:
    id: str
    level: int
    text: str


@dataclass
class SearchSegment:
    chapter_slug: str
    chapter_number: str
    chapter_title: str
    section_id: str
    heading: str
    heading_level: int
    chunks: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        plain = re.sub(r"\s+", " ", " ".join(self.chunks)).strip()
        return {
            "chapterSlug": self.chapter_slug,
            "chapterNumber": self.chapter_number,
            "chapterTitle": self.chapter_title,
            "sectionId": self.section_id,
            "heading": self.heading,
            "headingLevel": self.heading_level,
            "text": plain,
        }


@dataclass
class ChapterData:
    filename: str
    number: str
    slug: str
    title: str
    title_html: str
    lead: str
    lead_html: str
    body_html: str
    headings: list[HeadingItem]
    all_anchor_ids: list[str]
    search_segments: list[dict[str, Any]]
    reading_minutes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "filename": self.filename,
            "number": self.number,
            "slug": self.slug,
            "title": self.title,
            "titleHtml": self.title_html,
            "lead": self.lead,
            "leadHtml": self.lead_html,
            "bodyHtml": self.body_html,
            "headings": [
                {"id": h.id, "level": h.level, "text": h.text}
                for h in self.headings
            ],
            "allAnchorIds": self.all_anchor_ids,
            "readingMinutes": self.reading_minutes,
        }


def default_repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def slugify(text: str) -> str:
    """Build a deterministic, URL-safe, Unicode-friendly anchor slug."""
    cleaned = text.strip().lower()
    cleaned = re.sub(r"[^\w\u4e00-\u9fff\u3400-\u4dbf-]+", "-", cleaned, flags=re.UNICODE)
    cleaned = cleaned.replace("_", "-")
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-")
    return cleaned or "section"


BLOCK_TAG_RE = re.compile(
    r"</?(?:p|div|li|ul|ol|blockquote|pre|tr|td|th|table|thead|tbody|h[1-6]|hr|br)\b[^>]*>",
    re.IGNORECASE,
)


def strip_html_to_plain(rendered_html: str) -> str:
    """Convert generated safe HTML into normalized plain text without stray spaces around inline tags."""
    text = BLOCK_TAG_RE.sub(" ", rendered_html)
    text = HTML_TAG_RE.sub("", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def sanitize_url(raw_url: str) -> tuple[str | None, bool]:
    """Allow only http:, https:, fragment (#), and scheme-less relative paths.

    Returns (safe_url_or_None, is_external).
    """
    cleaned = raw_url.strip()
    if not cleaned:
        return None, False

    unescaped = html.unescape(cleaned)
    inspect = CONTROL_AND_WS_RE.sub("", unescaped)
    if not inspect:
        return None, False

    # Disallow protocol-relative URLs (//host/...)
    if inspect.startswith("//"):
        return None, False

    if inspect.startswith("#"):
        safe_frag = CONTROL_ONLY_RE.sub("", cleaned)
        return safe_frag, False

    prefix = re.split(r"[/?#]", inspect, maxsplit=1)[0]
    scheme_match = SCHEME_RE.match(prefix)
    if scheme_match:
        scheme = scheme_match.group(1).lower()
        if scheme in ("http", "https"):
            safe_abs = CONTROL_ONLY_RE.sub("", cleaned)
            return safe_abs, True
        return None, False

    safe_rel = CONTROL_ONLY_RE.sub("", cleaned)
    return safe_rel, False


def _allocate_unique_id(base: str, used_ids: set[str]) -> str:
    candidate = base
    suffix = 2
    while candidate in used_ids:
        candidate = f"{base}-{suffix}"
        suffix += 1
    used_ids.add(candidate)
    return candidate


def _rewrite_internal_url(
    url: str,
    *,
    chapter_slug: str,
    local_heading_map: dict[str, str],
    chapter_file_map: dict[str, str],
) -> str:
    """Rewrite intra-manual .md links and #local anchors into single-file hashes."""
    if url.startswith("#"):
        raw_frag = url[1:]
        frag_slug = slugify(raw_frag)
        if raw_frag in local_heading_map:
            return f"#{local_heading_map[raw_frag]}"
        if frag_slug in local_heading_map:
            return f"#{local_heading_map[frag_slug]}"
        return url

    # Sibling chapter link like ./02-foo.md or 02-foo.md#bar
    path_part, sep, frag_part = url.partition("#")
    normalized = path_part[2:] if path_part.startswith("./") else path_part
    if "/" not in normalized and normalized in chapter_file_map:
        target_slug = chapter_file_map[normalized]
        if sep and frag_part:
            return f"#{target_slug}--{slugify(frag_part)}"
        return f"#{target_slug}"

    return url


def _split_link_destination_and_title(raw_inner: str) -> tuple[str, str | None]:
    inner = raw_inner.strip()
    if not inner:
        return "", None

    if inner.startswith("<"):
        end_angle = inner.find(">")
        if end_angle != -1:
            url = inner[1:end_angle].strip()
            rest = inner[end_angle + 1 :].strip()
            title = _unquote_title(rest) if rest else None
            return url, title

    # Split URL and optional quoted title
    m = re.match(r'^(\S+)(?:\s+("([^"]*)"|\'([^\']*)\'))?\s*$', inner)
    if m:
        url = m.group(1)
        title = m.group(3) if m.group(3) is not None else m.group(4)
        return url, title
    return inner, None


def _unquote_title(raw: str) -> str | None:
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ('"', "'"):
        return raw[1:-1]
    return None


def _find_matching_bracket(text: str, open_pos: int) -> int:
    """Find matching ']' for '[' at open_pos, respecting escapes and backticks."""
    depth = 0
    i = open_pos
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "`":
            tick_end = i
            while tick_end < n and text[tick_end] == "`":
                tick_end += 1
            tick_len = tick_end - i
            close_pos = text.find("`" * tick_len, tick_end)
            if close_pos != -1:
                i = close_pos + tick_len
                continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _find_matching_paren(text: str, open_pos: int) -> int:
    """Find matching ')' for '(' at open_pos, handling nested balanced parens."""
    depth = 0
    i = open_pos
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def render_inline(
    text: str,
    *,
    chapter_slug: str = "",
    local_heading_map: dict[str, str] | None = None,
    chapter_file_map: dict[str, str] | None = None,
) -> str:
    """Render inline Markdown to XSS-safe HTML."""
    local_heading_map = local_heading_map or {}
    chapter_file_map = chapter_file_map or {}
    tokens: list[str] = []

    def stash(html_fragment: str) -> str:
        idx = len(tokens)
        tokens.append(html_fragment)
        return f"\x00T{idx}\x00"

    # Pass 1: Scan inline code spans, backslash escapes, images, and links
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]

        # Backslash escape
        if ch == "\\" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "\n":
                out.append(stash("<br>\n"))
                i += 2
                continue
            if nxt in ESCAPABLE_PUNCT:
                out.append(stash(html.escape(nxt, quote=True)))
                i += 2
                continue

        # Inline code span (` or ``...)
        if ch == "`":
            end_ticks = i
            while end_ticks < n and text[end_ticks] == "`":
                end_ticks += 1
            fence = text[i:end_ticks]
            # Find exact matching closing fence
            search_pos = end_ticks
            close_pos = -1
            while search_pos < n:
                idx = text.find(fence, search_pos)
                if idx == -1:
                    break
                before_ok = idx == end_ticks or text[idx - 1] != "`"
                after_pos = idx + len(fence)
                after_ok = after_pos == n or text[after_pos] != "`"
                if before_ok and after_ok:
                    close_pos = idx
                    break
                search_pos = idx + 1
            if close_pos != -1:
                raw_code = text[end_ticks:close_pos]
                if (
                    len(raw_code) >= 2
                    and raw_code.startswith(" ")
                    and raw_code.endswith(" ")
                    and raw_code.strip(" ")
                ):
                    raw_code = raw_code[1:-1]
                out.append(stash(f"<code>{html.escape(raw_code, quote=True)}</code>"))
                i = close_pos + len(fence)
                continue
            out.append(fence)
            i = end_ticks
            continue

        # Image ![alt](url) or Link [label](url)
        is_image = ch == "!" and i + 1 < n and text[i + 1] == "["
        if is_image or ch == "[":
            bracket_start = i + 1 if is_image else i
            bracket_end = _find_matching_bracket(text, bracket_start)
            if bracket_end != -1 and bracket_end + 1 < n and text[bracket_end + 1] == "(":
                paren_end = _find_matching_paren(text, bracket_end + 1)
                if paren_end != -1:
                    label_raw = text[bracket_start + 1 : bracket_end]
                    dest_raw = text[bracket_end + 2 : paren_end]
                    raw_url, title = _split_link_destination_and_title(dest_raw)
                    safe_url, is_external = sanitize_url(raw_url)
                    if is_image:
                        alt_text = html.escape(label_raw, quote=True)
                        if safe_url:
                            title_attr = (
                                f' title="{html.escape(title, quote=True)}"'
                                if title
                                else ""
                            )
                            img_html = (
                                f'<img src="{html.escape(safe_url, quote=True)}" '
                                f'alt="{alt_text}"{title_attr} loading="lazy">'
                            )
                            out.append(stash(img_html))
                        else:
                            out.append(stash(alt_text))
                    else:
                        rendered_label = render_inline(
                            label_raw,
                            chapter_slug=chapter_slug,
                            local_heading_map=local_heading_map,
                            chapter_file_map=chapter_file_map,
                        )
                        if safe_url:
                            resolved_url = _rewrite_internal_url(
                                safe_url,
                                chapter_slug=chapter_slug,
                                local_heading_map=local_heading_map,
                                chapter_file_map=chapter_file_map,
                            )
                            title_attr = (
                                f' title="{html.escape(title, quote=True)}"'
                                if title
                                else ""
                            )
                            ext_attr = (
                                ' target="_blank" rel="noopener noreferrer"'
                                if is_external
                                else ""
                            )
                            a_html = (
                                f'<a href="{html.escape(resolved_url, quote=True)}"'
                                f"{title_attr}{ext_attr}>{rendered_label}</a>"
                            )
                            out.append(stash(a_html))
                        else:
                            out.append(stash(rendered_label))
                    i = paren_end + 1
                    continue

        # Autolink <https://...>
        if ch == "<":
            auto_match = AUTOLINK_RE.match(text, i)
            if auto_match:
                raw_auto = auto_match.group(1)
                safe_url, _ = sanitize_url(raw_auto)
                if safe_url:
                    escaped_url = html.escape(safe_url, quote=True)
                    out.append(
                        stash(
                            f'<a href="{escaped_url}" target="_blank" '
                            f'rel="noopener noreferrer">{escaped_url}</a>'
                        )
                    )
                    i = auto_match.end()
                    continue

        out.append(ch)
        i += 1

    stage = "".join(out)

    # Pass 2: Escape ALL remaining raw HTML characters
    stage = html.escape(stage, quote=True)

    # Pass 3: Hard line breaks (two trailing spaces + newline)
    stage = re.sub(r" {2,}\n", "<br>\n", stage)

    # Pass 4: Emphasis & strikethrough (word-boundary safe for underscores)
    stage = re.sub(r"\*\*\*([^\s*](?:[^*]*?[^\s*])?)\*\*\*", r"<strong><em>\1</em></strong>", stage)
    stage = re.sub(
        r"(?<![\w\x00])___([^\s_](?:[^_]*?[^\s_])?)___(?![\w\x00])",
        r"<strong><em>\1</em></strong>",
        stage,
    )
    stage = re.sub(r"\*\*([^\s*](?:[^*]*?[^\s*])?)\*\*", r"<strong>\1</strong>", stage)
    stage = re.sub(
        r"(?<![\w\x00])__([^\s_](?:[^_]*?[^\s_])?)__(?![\w\x00])",
        r"<strong>\1</strong>",
        stage,
    )
    stage = re.sub(r"\*([^\s*](?:[^*]*?[^\s*])?)\*", r"<em>\1</em>", stage)
    stage = re.sub(
        r"(?<![\w\x00])_([^\s_](?:[^_]*?[^\s_])?)_(?![\w\x00])",
        r"<em>\1</em>",
        stage,
    )
    stage = re.sub(r"~~([^\s~](?:[^~]*?[^\s~])?)~~", r"<del>\1</del>", stage)

    # Pass 5: Restore stashed safe tokens
    def restore(match: re.Match[str]) -> str:
        return tokens[int(match.group(1))]

    # Tokens may not nest externally, single pass suffices (loop defensively)
    while "\x00T" in stage:
        next_stage = re.sub(r"\x00T(\d+)\x00", restore, stage)
        if next_stage == stage:
            break
        stage = next_stage

    return stage


def _split_table_row(line: str) -> list[str]:
    """Split a GFM table row respecting escaped pipes and inline code spans."""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]

    cells: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(s)
    in_code = False
    code_ticks = 0

    while i < n:
        ch = s[i]
        if ch == "\\" and i + 1 < n and s[i + 1] == "|" and not in_code:
            buf.append("|")
            i += 2
            continue
        if ch == "`":
            end = i
            while end < n and s[end] == "`":
                end += 1
            tick_len = end - i
            if not in_code:
                in_code = True
                code_ticks = tick_len
            elif tick_len == code_ticks:
                in_code = False
                code_ticks = 0
            buf.append(s[i:end])
            i = end
            continue
        if ch == "|" and not in_code:
            cells.append("".join(buf).strip())
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1

    cells.append("".join(buf).strip())
    return cells


def _parse_table_delimiter(line: str) -> list[str | None] | None:
    """Return column alignments if line is a valid GFM table delimiter row."""
    if "|" not in line and "-" not in line:
        return None
    stripped = line.strip()
    if not stripped or ("|" not in stripped):
        return None
    cells = _split_table_row(stripped)
    if not cells:
        return None
    alignments: list[str | None] = []
    for cell in cells:
        token = cell.strip()
        if not TABLE_DELIM_CELL_RE.match(token):
            return None
        left = token.startswith(":")
        right = token.endswith(":")
        if left and right:
            alignments.append("center")
        elif right:
            alignments.append("right")
        elif left:
            alignments.append("left")
        else:
            alignments.append(None)
    return alignments


def _is_table_start(lines: list[str], idx: int) -> bool:
    if idx + 1 >= len(lines):
        return False
    header_line = lines[idx]
    if "|" not in header_line:
        return False
    delim = _parse_table_delimiter(lines[idx + 1])
    if delim is None:
        return False
    header_cells = _split_table_row(header_line)
    return len(header_cells) == len(delim)


def _is_block_starter(lines: list[str], idx: int) -> bool:
    line = lines[idx]
    if not line.strip():
        return True
    if FENCE_OPEN_RE.match(line):
        return True
    if HEADING_RE.match(line):
        return True
    if HR_RE.match(line):
        return True
    if BLOCKQUOTE_RE.match(line):
        return True
    if UL_ITEM_RE.match(line) or OL_ITEM_RE.match(line):
        return True
    if _is_table_start(lines, idx):
        return True
    return False


def _render_code_block(code_lines: list[str], raw_lang: str) -> str:
    lang = re.sub(r"[^A-Za-z0-9_+#.-]+", "", raw_lang.strip().lower())
    display_lang = lang or "text"
    code_text = "\n".join(code_lines)
    escaped_code = html.escape(code_text, quote=True)
    lang_class = f' class="language-{html.escape(display_lang, quote=True)}"'
    return (
        f'<div class="code-block" data-lang="{html.escape(display_lang, quote=True)}">'
        f'<div class="code-header">'
        f'<span class="code-lang">{html.escape(display_lang, quote=True)}</span>'
        f'<button type="button" class="copy-btn" data-copy-code aria-label="复制代码">'
        f'<span class="copy-label">复制</span>'
        f"</button>"
        f"</div>"
        f"<pre><code{lang_class}>{escaped_code}</code></pre>"
        f"</div>"
    )


def _prescan_heading_ids(
    lines: list[str],
    *,
    chapter_slug: str,
    used_ids: set[str],
) -> tuple[dict[int, str], dict[str, str]]:
    """Pre-allocate stable unique anchor IDs for headings, skipping fenced code blocks.

    Returns (line_idx_to_anchor_id, local_slug_to_first_anchor_id).
    """
    line_to_id: dict[int, str] = {}
    local_map: dict[str, str] = {}
    in_fence_char = ""
    in_fence_len = 0

    for idx, line in enumerate(lines):
        if in_fence_char:
            close_re = re.compile(rf"^ {{0,3}}{re.escape(in_fence_char)}{{{in_fence_len},}}[ \t]*$")
            if close_re.match(line):
                in_fence_char = ""
                in_fence_len = 0
            continue

        fence_m = FENCE_OPEN_RE.match(line)
        if fence_m:
            fence = fence_m.group(1)
            in_fence_char = fence[0]
            in_fence_len = len(fence)
            continue

        heading_m = HEADING_RE.match(line)
        if not heading_m:
            continue

        level = len(heading_m.group(1))
        if level < 2:
            continue

        raw_text = heading_m.group(2).strip()
        plain = strip_html_to_plain(render_inline(raw_text))
        h_slug = slugify(plain)
        base_id = f"{chapter_slug}--{h_slug}" if chapter_slug else h_slug
        anchor_id = _allocate_unique_id(base_id, used_ids)
        line_to_id[idx] = anchor_id
        local_map.setdefault(h_slug, anchor_id)
        local_map.setdefault(plain, anchor_id)

    return line_to_id, local_map


def render_markdown(
    markdown_text: str,
    *,
    chapter_slug: str = "",
    chapter_number: str = "",
    chapter_title_fallback: str = "",
    used_ids: set[str] | None = None,
    chapter_file_map: dict[str, str] | None = None,
    extract_chapter_header: bool = False,
) -> dict[str, Any]:
    """Compile Markdown into sanitized HTML, structured TOC headings, and search segments."""
    if used_ids is None:
        used_ids = set()
    chapter_file_map = chapter_file_map or {}

    lines = markdown_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    line_to_id, local_heading_map = _prescan_heading_ids(
        lines,
        chapter_slug=chapter_slug,
        used_ids=used_ids,
    )

    headings: list[HeadingItem] = []
    all_anchor_ids: list[str] = []
    title_plain = chapter_title_fallback
    title_html = html.escape(chapter_title_fallback, quote=True)
    lead_plain = ""
    lead_html = ""
    captured_h1 = False

    segments: list[SearchSegment] = []

    def ensure_segment() -> SearchSegment:
        if not segments:
            segments.append(
                SearchSegment(
                    chapter_slug=chapter_slug,
                    chapter_number=chapter_number,
                    chapter_title=title_plain,
                    section_id=chapter_slug or "top",
                    heading=title_plain or chapter_slug or "概述",
                    heading_level=1,
                )
            )
        return segments[-1]

    def record_text(plain: str) -> None:
        if plain:
            ensure_segment().chunks.append(plain)

    def render_inline_ctx(raw: str) -> str:
        return render_inline(
            raw,
            chapter_slug=chapter_slug,
            local_heading_map=local_heading_map,
            chapter_file_map=chapter_file_map,
        )

    def parse_list(src_lines: list[str], start: int, *, top_level: bool) -> tuple[str, int]:
        first_ul = UL_ITEM_RE.match(src_lines[start])
        first_ol = OL_ITEM_RE.match(src_lines[start])
        if first_ul:
            tag = "ul"
            base_indent = len(first_ul.group(1))
            start_attr = ""
        elif first_ol:
            tag = "ol"
            base_indent = len(first_ol.group(1))
            start_num = int(first_ol.group(2))
            start_attr = f' start="{start_num}"' if start_num != 1 else ""
        else:
            return "", start + 1

        items_html: list[str] = []
        i = start
        n = len(src_lines)

        while i < n:
            line = src_lines[i]
            if not line.strip():
                # Peek ahead: if next non-blank line continues same list level, consume blank
                peek = i + 1
                while peek < n and not src_lines[peek].strip():
                    peek += 1
                if peek < n:
                    m_next = UL_ITEM_RE.match(src_lines[peek]) if tag == "ul" else OL_ITEM_RE.match(src_lines[peek])
                    if m_next and len(m_next.group(1)) == base_indent:
                        i = peek
                        continue
                break

            m_cur = UL_ITEM_RE.match(line) if tag == "ul" else OL_ITEM_RE.match(line)
            if not m_cur or len(m_cur.group(1)) != base_indent:
                break

            item_first = m_cur.group(3)
            i += 1

            # Collect indented continuation / nested lines belonging to this list item
            cont_lines: list[str] = []
            while i < n:
                nxt = src_lines[i]
                if not nxt.strip():
                    # Include blank line only if followed by indented content for this item
                    peek = i + 1
                    while peek < n and not src_lines[peek].strip():
                        peek += 1
                    if peek < n:
                        lead_spaces = len(src_lines[peek]) - len(src_lines[peek].lstrip(" "))
                        if lead_spaces > base_indent:
                            cont_lines.append("")
                            i += 1
                            continue
                    break

                lead_spaces = len(nxt) - len(nxt.lstrip(" "))
                if lead_spaces > base_indent:
                    cont_lines.append(nxt)
                    i += 1
                    continue

                # Same or lower indent: stop if block starter (new item, heading, etc.)
                if _is_block_starter(src_lines, i):
                    break
                # Lazy continuation of current item text
                cont_lines.append(nxt.strip())
                i += 1

            # Split plain text continuation from nested lists/blocks
            inline_parts = [item_first]
            nested_blocks: list[str] = []
            j = 0
            while j < len(cont_lines):
                cl = cont_lines[j]
                if not cl.strip():
                    j += 1
                    continue
                if UL_ITEM_RE.match(cl) or OL_ITEM_RE.match(cl):
                    sub_html, j = parse_list(cont_lines, j, top_level=False)
                    if sub_html:
                        nested_blocks.append(sub_html)
                    continue
                if FENCE_OPEN_RE.match(cl.lstrip(" ")):
                    dedented = [line[min(len(line) - len(line.lstrip(" ")), base_indent + 2):] for line in cont_lines[j:]]
                    sub_html, consumed = parse_blocks(dedented, top_level=False, line_offset=-1)
                    nested_blocks.append(sub_html)
                    j += consumed
                    continue
                inline_parts.append(cl.strip())
                j += 1

            joined_text = "\n".join(inline_parts)
            task_m = TASK_PREFIX_RE.match(joined_text)
            li_class = ""
            prefix_html = ""
            if task_m:
                checked = task_m.group(1).lower() == "x"
                li_class = ' class="task-item"'
                box_cls = "task-box checked" if checked else "task-box"
                prefix_html = f'<span class="{box_cls}" aria-hidden="true"></span>'
                joined_text = task_m.group(2)

            rendered_item = render_inline_ctx(joined_text)
            record_text(strip_html_to_plain(rendered_item))

            nested_str = "".join(nested_blocks)
            items_html.append(f"<li{li_class}>{prefix_html}{rendered_item}{nested_str}</li>")

        return f"<{tag}{start_attr}>{''.join(items_html)}</{tag}>", i

    def parse_blocks(
        src_lines: list[str],
        *,
        top_level: bool,
        line_offset: int = 0,
    ) -> tuple[str, int]:
        nonlocal title_plain, title_html, lead_plain, lead_html, captured_h1
        blocks: list[str] = []
        i = 0
        n = len(src_lines)

        while i < n:
            line = src_lines[i]
            if not line.strip():
                i += 1
                continue

            # 1. Fenced code block
            fence_m = FENCE_OPEN_RE.match(line)
            if fence_m:
                fence = fence_m.group(1)
                raw_lang = fence_m.group(2) or ""
                close_re = re.compile(rf"^ {{0,3}}{re.escape(fence[0])}{{{len(fence)},}}[ \t]*$")
                code_lines: list[str] = []
                i += 1
                while i < n:
                    if close_re.match(src_lines[i]):
                        i += 1
                        break
                    code_lines.append(src_lines[i])
                    i += 1
                blocks.append(_render_code_block(code_lines, raw_lang))
                record_text("\n".join(code_lines))
                continue

            # 2. ATX Heading (h1-h6)
            heading_m = HEADING_RE.match(line)
            if heading_m:
                level = len(heading_m.group(1))
                raw_heading = heading_m.group(2).strip()
                rendered = render_inline_ctx(raw_heading)
                plain = strip_html_to_plain(rendered)
                abs_line = line_offset + i if line_offset >= 0 else -1

                if top_level and level == 1 and extract_chapter_header and not captured_h1:
                    captured_h1 = True
                    title_plain = plain or title_plain
                    title_html = rendered or title_html
                    # Update initial search segment title if already created, or create now
                    if not segments:
                        segments.append(
                            SearchSegment(
                                chapter_slug=chapter_slug,
                                chapter_number=chapter_number,
                                chapter_title=title_plain,
                                section_id=chapter_slug or "top",
                                heading=title_plain,
                                heading_level=1,
                            )
                        )
                    else:
                        segments[0].chapter_title = title_plain
                        segments[0].heading = title_plain

                    i += 1
                    # Check if immediately followed by a lead blockquote (> ...)
                    peek = i
                    while peek < n and not src_lines[peek].strip():
                        peek += 1
                    if peek < n and BLOCKQUOTE_RE.match(src_lines[peek]):
                        quote_lines: list[str] = []
                        q_idx = peek
                        while q_idx < n:
                            qm = BLOCKQUOTE_RE.match(src_lines[q_idx])
                            if qm:
                                quote_lines.append(qm.group(1))
                                q_idx += 1
                            else:
                                break
                        # Only extract as editorial lead if it's NOT a [!WARNING]/[!TIP] callout
                        first_q = quote_lines[0].strip() if quote_lines else ""
                        if quote_lines and not CALLOUT_RE.match(first_q):
                            lead_rendered, _ = parse_blocks(quote_lines, top_level=False, line_offset=-1)
                            lead_html = lead_rendered
                            lead_plain = strip_html_to_plain(lead_rendered)
                            i = q_idx
                    continue

                if level == 1:
                    blocks.append(f"<h1>{rendered}</h1>")
                    record_text(plain)
                    i += 1
                    continue

                anchor_id = line_to_id.get(abs_line)
                if not anchor_id:
                    base_id = f"{chapter_slug}--{slugify(plain)}" if chapter_slug else slugify(plain)
                    anchor_id = _allocate_unique_id(base_id, used_ids)

                all_anchor_ids.append(anchor_id)
                if top_level and level in (2, 3):
                    headings.append(HeadingItem(id=anchor_id, level=level, text=plain))
                    segments.append(
                        SearchSegment(
                            chapter_slug=chapter_slug,
                            chapter_number=chapter_number,
                            chapter_title=title_plain,
                            section_id=anchor_id,
                            heading=plain,
                            heading_level=level,
                        )
                    )
                    anchor_link = (
                        f'<a class="heading-anchor" href="#{html.escape(anchor_id, quote=True)}" '
                        f'aria-label="定位到此小节">#</a>'
                    )
                    blocks.append(
                        f'<h{level} id="{html.escape(anchor_id, quote=True)}">'
                        f"{rendered}{anchor_link}</h{level}>"
                    )
                else:
                    blocks.append(
                        f'<h{level} id="{html.escape(anchor_id, quote=True)}">{rendered}</h{level}>'
                    )
                    record_text(plain)

                i += 1
                continue

            # 3. Horizontal rule
            if HR_RE.match(line):
                blocks.append("<hr>")
                i += 1
                continue

            # 4. Blockquote / Callout
            bq_m = BLOCKQUOTE_RE.match(line)
            if bq_m:
                bq_lines: list[str] = []
                while i < n:
                    m_cur = BLOCKQUOTE_RE.match(src_lines[i])
                    if m_cur:
                        bq_lines.append(m_cur.group(1))
                        i += 1
                    elif src_lines[i].strip() and not _is_block_starter(src_lines, i):
                        # Lazy continuation inside blockquote
                        bq_lines.append(src_lines[i].strip())
                        i += 1
                    else:
                        break

                callout_kind = None
                if bq_lines:
                    cm = CALLOUT_RE.match(bq_lines[0].strip())
                    if cm:
                        callout_kind = cm.group(1).lower()
                        bq_lines = bq_lines[1:]

                inner_html, _ = parse_blocks(bq_lines, top_level=False, line_offset=-1)
                if callout_kind:
                    label = CALLOUT_LABELS.get(callout_kind, callout_kind.upper())
                    blocks.append(
                        f'<blockquote class="callout callout-{callout_kind}">'
                        f'<p class="callout-title">{html.escape(label, quote=True)}</p>'
                        f"{inner_html}</blockquote>"
                    )
                else:
                    blocks.append(f"<blockquote>{inner_html}</blockquote>")
                continue

            # 5. GFM Table
            if _is_table_start(src_lines, i):
                headers = _split_table_row(src_lines[i])
                aligns = _parse_table_delimiter(src_lines[i + 1]) or [None] * len(headers)
                i += 2
                rows: list[list[str]] = []
                while i < n:
                    row_line = src_lines[i]
                    if not row_line.strip() or "|" not in row_line:
                        break
                    if FENCE_OPEN_RE.match(row_line) or HEADING_RE.match(row_line) or HR_RE.match(row_line):
                        break
                    rows.append(_split_table_row(row_line))
                    i += 1

                th_parts: list[str] = []
                for col_idx, cell in enumerate(headers):
                    align = aligns[col_idx] if col_idx < len(aligns) else None
                    style_attr = f' style="text-align:{align}"' if align else ""
                    rendered_cell = render_inline_ctx(cell)
                    record_text(strip_html_to_plain(rendered_cell))
                    th_parts.append(f"<th{style_attr}>{rendered_cell}</th>")

                tr_parts: list[str] = []
                col_count = len(headers)
                for row in rows:
                    td_parts: list[str] = []
                    for col_idx in range(col_count):
                        cell = row[col_idx] if col_idx < len(row) else ""
                        align = aligns[col_idx] if col_idx < len(aligns) else None
                        style_attr = f' style="text-align:{align}"' if align else ""
                        rendered_cell = render_inline_ctx(cell)
                        record_text(strip_html_to_plain(rendered_cell))
                        td_parts.append(f"<td{style_attr}>{rendered_cell}</td>")
                    tr_parts.append(f"<tr>{''.join(td_parts)}</tr>")

                tbody = f"<tbody>{''.join(tr_parts)}</tbody>" if tr_parts else "<tbody></tbody>"
                blocks.append(
                    '<div class="table-wrap"><table>'
                    f"<thead><tr>{''.join(th_parts)}</tr></thead>"
                    f"{tbody}</table></div>"
                )
                continue

            # 6. Lists (unordered & ordered)
            if UL_ITEM_RE.match(line) or OL_ITEM_RE.match(line):
                list_html, i = parse_list(src_lines, i, top_level=top_level)
                blocks.append(list_html)
                continue

            # 7. Paragraph
            para_lines: list[str] = [line]
            i += 1
            while i < n:
                if _is_block_starter(src_lines, i):
                    break
                para_lines.append(src_lines[i])
                i += 1
            rendered_para = render_inline_ctx("\n".join(para_lines))
            record_text(strip_html_to_plain(rendered_para))
            blocks.append(f"<p>{rendered_para}</p>")

        return "\n".join(blocks), i

    body_html, _ = parse_blocks(lines, top_level=True, line_offset=0)

    # Backfill chapter title into all segments in case segments existed before H1
    for seg in segments:
        seg.chapter_title = title_plain

    return {
        "title": title_plain,
        "title_html": title_html,
        "lead": lead_plain,
        "lead_html": lead_html,
        "html": body_html,
        "headings": headings,
        "all_anchor_ids": all_anchor_ids,
        "search_segments": [s.to_dict() for s in segments if s.heading or s.chunks],
    }


def estimate_reading_minutes(plain_text: str) -> int:
    cjk_count = len(CJK_CHAR_RE.findall(plain_text))
    latin_count = len(LATIN_WORD_RE.findall(plain_text))
    minutes = (cjk_count / 380.0) + (latin_count / 220.0)
    return max(1, math.ceil(minutes))


def discover_chapter_files(docs_dir: Path) -> list[Path]:
    """Return sorted [0-9][0-9]-*.md files in docs_dir, skipping README.md."""
    if not docs_dir.is_dir():
        return []
    matched: list[Path] = []
    for entry in docs_dir.iterdir():
        if not entry.is_file():
            continue
        if entry.name.lower() == "readme.md":
            continue
        if CHAPTER_FILE_RE.match(entry.name):
            matched.append(entry)
    matched.sort(key=lambda p: p.name)
    return matched


def read_plugin_metadata(plugin_json_path: Path) -> dict[str, str]:
    if not plugin_json_path.is_file():
        raise FileNotFoundError(f"Plugin manifest not found: {plugin_json_path}")
    try:
        data = json.loads(plugin_json_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {plugin_json_path}: {exc}") from exc

    version = data.get("version")
    if not isinstance(version, str) or not version.strip():
        raise ValueError(f"Missing non-empty 'version' string in {plugin_json_path}")

    repo_url = data.get("repository")
    if not isinstance(repo_url, str) or not repo_url.strip():
        repo_url = "https://github.com/rayyyduan/dev-lead"

    description = data.get("description")
    if not isinstance(description, str) or not description.strip():
        description = "dev-lead multi-harness Dev Lead workflow product manual."

    return {
        "version": version.strip(),
        "repo_url": repo_url.strip().rstrip("/"),
        "description": description.strip(),
    }


def load_chapters(docs_dir: Path) -> list[ChapterData]:
    """Parse all numbered chapter Markdown files in docs_dir."""
    chapter_files = discover_chapter_files(docs_dir)
    if not chapter_files:
        raise FileNotFoundError(
            f"No numbered chapter files matching '[0-9][0-9]-*.md' found in: {docs_dir}"
        )

    used_ids: set[str] = {"top", "manual", "article-main", "article-root"}
    chapter_slugs: list[tuple[Path, str, str]] = []
    chapter_file_map: dict[str, str] = {}

    for path in chapter_files:
        m = CHAPTER_FILE_RE.match(path.name)
        assert m is not None
        number = m.group(1)
        slug = _allocate_unique_id(slugify(path.stem), used_ids)
        chapter_slugs.append((path, number, slug))
        chapter_file_map[path.name] = slug

    chapters: list[ChapterData] = []
    for path, number, slug in chapter_slugs:
        raw_md = path.read_text(encoding="utf-8")
        m = CHAPTER_FILE_RE.match(path.name)
        fallback_title = m.group(2).replace("-", " ").replace("_", " ").strip() if m else path.stem
        parsed = render_markdown(
            raw_md,
            chapter_slug=slug,
            chapter_number=number,
            chapter_title_fallback=fallback_title,
            used_ids=used_ids,
            chapter_file_map=chapter_file_map,
            extract_chapter_header=True,
        )
        all_plain = " ".join(
            [parsed["title"], parsed["lead"]]
            + [seg.get("text", "") for seg in parsed["search_segments"]]
        )
        reading_minutes = estimate_reading_minutes(all_plain)
        chapters.append(
            ChapterData(
                filename=path.name,
                number=number,
                slug=slug,
                title=parsed["title"],
                title_html=parsed["title_html"],
                lead=parsed["lead"],
                lead_html=parsed["lead_html"],
                body_html=parsed["html"],
                headings=parsed["headings"],
                all_anchor_ids=parsed["all_anchor_ids"],
                search_segments=parsed["search_segments"],
                reading_minutes=reading_minutes,
            )
        )

    return chapters


def _render_nav_html(chapters: list[ChapterData], active_slug: str) -> str:
    items: list[str] = []
    for ch in chapters:
        is_active = ch.slug == active_slug
        cls = "chapter-link active" if is_active else "chapter-link"
        aria = ' aria-current="page"' if is_active else ""
        items.append(
            f'      <li><a class="{cls}" href="#{html.escape(ch.slug, quote=True)}" '
            f'data-chapter-link="{html.escape(ch.slug, quote=True)}"{aria}>'
            f'<span class="chapter-num">{html.escape(ch.number, quote=True)}</span>'
            f'<span class="chapter-label">{html.escape(ch.title, quote=True)}</span>'
            f"</a></li>"
        )
    return "\n".join(items)


def _render_toc_html(ch: ChapterData) -> str:
    if not ch.headings:
        return '<p class="toc-empty">本章无二级小节</p>'
    items: list[str] = []
    for idx, heading in enumerate(ch.headings):
        cls = "toc-link"
        if heading.level == 3:
            cls += " level-3"
        if idx == 0:
            cls += " active"
        items.append(
            f'<li><a class="{cls}" href="#{html.escape(heading.id, quote=True)}" '
            f'data-toc-id="{html.escape(heading.id, quote=True)}">'
            f"{html.escape(heading.text, quote=True)}</a></li>"
        )
    return f'<ul class="toc-list">{"".join(items)}</ul>'


def _render_initial_article_html(chapters: list[ChapterData], index: int = 0) -> str:
    ch = chapters[index]
    lead_block = f'<div class="chapter-lead">{ch.lead_html}</div>' if ch.lead_html else ""

    inline_toc = ""
    if ch.headings:
        toc_items = "".join(
            f'<li><a class="inline-toc-link{" level-3" if h.level == 3 else ""}" '
            f'href="#{html.escape(h.id, quote=True)}">{html.escape(h.text, quote=True)}</a></li>'
            for h in ch.headings
        )
        inline_toc = (
            f'<details class="inline-toc">'
            f"<summary>本页目录（{len(ch.headings)} 节）</summary>"
            f'<ul class="inline-toc-list">{toc_items}</ul>'
            f"</details>"
        )

    pager_html = ""
    prev_ch = chapters[index - 1] if index > 0 else None
    next_ch = chapters[index + 1] if index < len(chapters) - 1 else None
    if prev_ch or next_ch:
        parts = ['<nav class="chapter-pager" aria-label="章节翻页">']
        if prev_ch:
            parts.append(
                f'<a class="pager-link pager-prev" href="#{html.escape(prev_ch.slug, quote=True)}" '
                f'data-chapter-link="{html.escape(prev_ch.slug, quote=True)}">'
                f'<span class="pager-dir">← 上一章</span>'
                f'<span class="pager-title">{html.escape(prev_ch.number + " · " + prev_ch.title, quote=True)}</span>'
                f"</a>"
            )
        if next_ch:
            parts.append(
                f'<a class="pager-link pager-next" href="#{html.escape(next_ch.slug, quote=True)}" '
                f'data-chapter-link="{html.escape(next_ch.slug, quote=True)}">'
                f'<span class="pager-dir">下一章 →</span>'
                f'<span class="pager-title">{html.escape(next_ch.number + " · " + next_ch.title, quote=True)}</span>'
                f"</a>"
            )
        parts.append("</nav>")
        pager_html = "".join(parts)

    return (
        f'<article class="chapter-article" data-chapter="{html.escape(ch.slug, quote=True)}">'
        f'<header class="chapter-header">'
        f'<div class="chapter-meta">'
        f"<span>第 {html.escape(ch.number, quote=True)} 章 / 共 {len(chapters)} 章</span>"
        f'<span class="chapter-meta-sep">·</span>'
        f"<span>约 {ch.reading_minutes} 分钟阅读</span>"
        f"</div>"
        f'<h1 class="chapter-title" id="{html.escape(ch.slug, quote=True)}">{ch.title_html}</h1>'
        f"{lead_block}"
        f"</header>"
        f"{inline_toc}"
        f'<div class="prose">{ch.body_html}</div>'
        f"{pager_html}"
        f"</article>"
    )


def serialize_json_for_script(payload: dict[str, Any]) -> str:
    """Serialize JSON safely for inline <script type="application/json"> embedding."""
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("</", "<\\/")
        .replace("<!--", "\\u003c!--")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def build_site(
    *,
    docs_dir: Path,
    out_path: Path,
    src_dir: Path,
    plugin_json_path: Path,
) -> dict[str, Any]:
    """Compile the complete single-file static manual site."""
    meta = read_plugin_metadata(plugin_json_path)
    chapters = load_chapters(docs_dir)

    template_path = src_dir / "template.html"
    css_path = src_dir / "styles.css"
    js_path = src_dir / "app.js"
    for required in (template_path, css_path, js_path):
        if not required.is_file():
            raise FileNotFoundError(f"Required site source file not found: {required}")

    template_text = template_path.read_text(encoding="utf-8")
    css_text = css_path.read_text(encoding="utf-8")
    js_text = js_path.read_text(encoding="utf-8")

    search_index: list[dict[str, Any]] = []
    for ch in chapters:
        search_index.extend(ch.search_segments)

    site_data = {
        "version": meta["version"],
        "repoUrl": meta["repo_url"],
        "chapters": [ch.to_dict() for ch in chapters],
        "searchIndex": search_index,
    }

    first_ch = chapters[0]
    replacements: dict[str, str] = {
        "{{VERSION}}": html.escape(meta["version"], quote=True),
        "{{SITE_DESCRIPTION}}": html.escape(
            f"dev-lead v{meta['version']} 产品说明书 — {meta['description']}",
            quote=True,
        ),
        "{{REPO_URL}}": html.escape(meta["repo_url"], quote=True),
        "{{CHAPTER_COUNT}}": str(len(chapters)),
        "{{INITIAL_NAV_HTML}}": _render_nav_html(chapters, first_ch.slug),
        "{{INITIAL_ARTICLE_HTML}}": _render_initial_article_html(chapters, 0),
        "{{INITIAL_TOC_HTML}}": _render_toc_html(first_ch),
        "{{INLINE_CSS}}": css_text,
        "{{INLINE_JS}}": js_text,
        "{{SITE_DATA_JSON}}": serialize_json_for_script(site_data),
    }

    rendered_html = TEMPLATE_TOKEN_RE.sub(
        lambda m: replacements.get(m.group(0), m.group(0)),
        template_text,
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(rendered_html, encoding="utf-8")

    return {
        "version": meta["version"],
        "repo_url": meta["repo_url"],
        "chapters": len(chapters),
        "search_entries": len(search_index),
        "out_path": str(out_path),
        "bytes": len(rendered_html.encode("utf-8")),
    }


def build_arg_parser() -> argparse.ArgumentParser:
    repo = default_repo_root()
    parser = argparse.ArgumentParser(
        description=(
            "Build the zero-dependency dev-lead product manual single-file site "
            "from docs/manual/[0-9][0-9]-*.md and plugins/dev-lead-panel/plugin.json."
        )
    )
    parser.add_argument(
        "--docs-dir",
        type=Path,
        default=repo / "docs" / "manual",
        help="Directory containing numbered manual chapters [0-9][0-9]-*.md (default: docs/manual)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=repo / "site" / "dist" / "index.html",
        help="Output path for compiled single-file HTML (default: site/dist/index.html)",
    )
    parser.add_argument(
        "--src-dir",
        type=Path,
        default=repo / "site" / "src",
        help="Directory containing template.html, styles.css, and app.js (default: site/src)",
    )
    parser.add_argument(
        "--plugin-json",
        type=Path,
        default=repo / "plugins" / "dev-lead-panel" / "plugin.json",
        help="Path to plugin.json version SSOT (default: plugins/dev-lead-panel/plugin.json)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        summary = build_site(
            docs_dir=args.docs_dir,
            out_path=args.out,
            src_dir=args.src_dir,
            plugin_json_path=args.plugin_json,
        )
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    size_kb = summary["bytes"] / 1024.0
    print(
        f"Built dev-lead manual site v{summary['version']}: "
        f"{summary['chapters']} chapter(s), {summary['search_entries']} search segment(s), "
        f"{size_kb:.1f} KiB -> {summary['out_path']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
