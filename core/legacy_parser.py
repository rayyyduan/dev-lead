"""Tolerant Markdown parser for one-time migration of legacy v0.4.0 `state.md` files."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import url2pathname

from .utils import extract_ext_refs, normalize_role, now_ms, parse_timestamp_ms
from .watchdog import extract_depends_on

VIDEO_EXTS = {".mp4", ".mov", ".webm", ".m4v"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"}
REPORT_EXTS = {".md", ".markdown", ".txt"}

_PLACEHOLDER_RE = re.compile(
    r"^(?:[（(]\s*(?:待补充|待填|待定|可选|无|暂无|空|none|n/a|tbd|todo|optional)[^）)]*[）)]"
    r"|(?:待补充|待填|待定|可选|无|暂无|空|none|n/a|tbd|todo|optional)"
    r"|暂无(?:监听|任务|进行中|待拍板)?|无(?:监听|任务|进行中|待拍板)?|[-—–_~.·]+|\.{3})$",
    re.IGNORECASE,
)
_TOP_BULLET_RE = re.compile(r"^ {0,1}(?:[-*]|\d+[.)])\s+")
_ANY_BULLET_RE = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+")
_SECTION_RE = re.compile(r"^##\s+(.+)$")
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\n]+)\)")
_SINCE_RE = re.compile(
    r"`?since\s*[:：]\s*(\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?|\d{2}-\d{2}\s+\d{2}:\d{2})`?",
    re.IGNORECASE,
)
_STARTED_RE = re.compile(
    r"`?\bstarted\s*[:：]\s*(\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?|\d{2}-\d{2}\s+\d{2}:\d{2})`?",
    re.IGNORECASE,
)
_AGENT_RE = re.compile(r"\bagent=([A-Za-z0-9._/-]+)`?(?:\s*`?(\[flash\])`?)?", re.IGNORECASE)
_SUMMARY_RE = re.compile(r"(?:^|[\s(`\"'[：:/])(reports/[^\s)`\"'<>|，。；;\\]+?\.summary\.md)")
_QUEUED_RE = re.compile(r"(?:排期中|待启动|\bqueued\b)", re.IGNORECASE)
_EVIDENCE_RE = re.compile(r"^(?:\*\*)?(?:证据|附件|链接|参考|Evidence|Links?)(?:\*\*)?\s*[:：](?:\*\*)?\s*(.*)$", re.I)
_OPTIONS_RE = re.compile(r"^(?:\*\*)?(?:选项|方案|可选|Options?)(?:\*\*)?\s*[:：](?:\*\*)?\s*(.*)$", re.I)
_BODY_LABEL_RE = re.compile(
    r"^(?:\*\*)?(?:背景|原因|现状|风险|影响范围|影响|说明|详情|上下文|补充|交付关口|Context|Background|Reason|Risk|Impact)(?:\*\*)?\s*[:：](?:\*\*)?\s*",
    re.I,
)
_ISSUE_LABEL_RE = re.compile(r"^(?:issue|pr|mr|bug|ticket|单号|工单)?\s*#(\d+)$", re.I)
_BACKTICK_ISSUE_RE = re.compile(r"`#(\d+)`")
_WS_PREFIX_RE = re.compile(r"^(?:\*\*)?(?:工作目录|Workspace)(?:\*\*)?\s*[:：](?:\*\*)?\s*(.*)$", re.I)
_MON_PREFIX_RE = re.compile(r"^(?:\*\*)?(?:当前监听|后台监听|监听项?|Monitors?)(?:\*\*)?\s*[:：](?:\*\*)?\s*(.*)$", re.I)


def _strip_wrappers(text: str) -> str:
    val = str(text or "").strip()
    for w in ("**", "__"):
        while len(val) >= 4 and val.startswith(w) and val.endswith(w) and w not in val[2:-2]:
            val = val[2:-2].strip()
    while len(val) >= 2 and val[0] == val[-1] and val[0] in ("`", '"', "'") and val[0] not in val[1:-1]:
        val = val[1:-1].strip()
    return val


def _is_placeholder(text: str) -> bool:
    cleaned = _strip_wrappers(text)
    return not cleaned or bool(_PLACEHOLDER_RE.match(cleaned))


def _group_bullets(lines: list[str]) -> list[list[str]]:
    blocks: list[list[str]] = []
    cur: list[str] | None = None
    for raw in lines:
        s = raw.strip()
        if not s or (s.startswith("<!--") and s.endswith("-->")):
            continue
        if _TOP_BULLET_RE.match(raw):
            if cur:
                blocks.append(cur)
            cur = [raw]
        elif cur is not None:
            cur.append(raw)
    if cur:
        blocks.append(cur)
    return blocks


def _classify_evidence(label: str, target: str, lead_dir: Path) -> dict[str, Any]:
    clean_target = target.strip().strip("<>")
    m_title = re.match(r'^(\S+)\s+["\'].*["\']$', clean_target)
    if m_title:
        clean_target = m_title.group(1)
    if re.match(r"^https?://", clean_target, re.I):
        host = urlparse(clean_target).hostname or clean_target
        return {"kind": "link", "label": label.strip() or host, "url": clean_target, "rawTarget": clean_target}
    p_str = clean_target
    if p_str.startswith("file://"):
        p_str = url2pathname(urlparse(p_str).path)
    p = Path(p_str).expanduser()
    abs_path = p.resolve() if p.is_absolute() else (lead_dir / p).resolve()
    ext = abs_path.suffix.lower()
    kind, default_label = "report", abs_path.name or "文件"
    if ext in VIDEO_EXTS:
        kind, default_label = "video", "录屏"
    elif ext in IMAGE_EXTS:
        kind, default_label = "image", "截图"
    elif ext in REPORT_EXTS:
        kind, default_label = "report", "详报"
    return {
        "kind": kind,
        "label": label.strip() or default_label,
        "path": str(abs_path),
        "rawTarget": clean_target,
        "fileUri": abs_path.as_uri(),
        "exists": abs_path.exists(),
    }


def _parse_option_seg(seg: str) -> dict[str, Any] | None:
    text = seg.strip()
    if not text:
        return None
    rec = False
    if re.match(r"^[★⭐☆]\s*", text) or re.search(r"\s*[★⭐☆]$", text):
        rec = True
        text = re.sub(r"^[★⭐☆]+\s*|\s*[★⭐☆]+$", "", text)
    if re.search(r"[（(\[]\s*(?:推荐|recommended)\s*[）)\]]", text, re.I):
        rec = True
        text = re.sub(r"\s*[（(\[]\s*(?:推荐|recommended)\s*[）)\]]\s*", " ", text, flags=re.I)
    text = _strip_wrappers(text)
    return {"label": text, "recommended": rec} if text else None


def _extract_id_and_title(raw_header: str) -> tuple[str, str, str]:
    working = raw_header.strip()
    dec_id, inline_body = "", ""
    m_bc = re.match(r"^\*\*([^*]+)\*\*\s*[:：]\s*(.+)$", working)
    m_bo = None if m_bc else re.match(r"^\*\*([^*]+)\*\*\s*(.*)$", working)
    cand = working
    if m_bc:
        inner, after = m_bc.group(1).strip(), m_bc.group(2).strip()
        if re.match(r"^(?:P\d+|T\d+(?:-\d+)?|D\d+)$", inner, re.I):
            dec_id, cand = inner.upper(), after
        else:
            cand, inline_body = inner, after
    elif m_bo:
        cand = m_bo.group(1).strip()
        inline_body = re.sub(r"^[:：—–\-·•]\s*", "", m_bo.group(2).strip())

    m_paren = re.match(r"^(P\d+|T\d+(?:-\d+)?|D\d+)\s*[（(]([^）)]+)[）)]\s*(.*)$", cand, re.I)
    if m_paren:
        dec_id = dec_id or m_paren.group(1).upper()
        rest = re.sub(r"^[:：—–\-·•]\s*", "", m_paren.group(3).strip())
        cand = f"{m_paren.group(2).strip()} {rest}".strip()
    else:
        m_sep = re.match(r"^(P\d+|T\d+(?:-\d+)?|D\d+)\s*(?:[·•:：\-—–]\s*|\s+)(.+)$", cand, re.I)
        if m_sep:
            dec_id = dec_id or m_sep.group(1).upper()
            cand = m_sep.group(2).strip()
        elif not dec_id and re.match(r"^(P\d+|T\d+(?:-\d+)?|D\d+)$", cand, re.I):
            dec_id, cand, inline_body = cand.upper(), inline_body, ""

    title = re.sub(r"\*\*([^*]+)\*\*", r"\1", _LINK_RE.sub(r"\1", cand)).strip(" :：·•-—–")
    title = re.sub(r"\s{2,}", " ", title).strip()
    if not title and inline_body:
        title, inline_body = _LINK_RE.sub(r"\1", inline_body).replace("**", "").strip(), ""
    return dec_id, title, inline_body


def _parse_decision_block(
    block: list[str], lead_name: str, lead_dir: Path, fallback_ms: int, ref_ms: int
) -> dict[str, Any] | None:
    first = _ANY_BULLET_RE.sub("", block[0]).strip()
    if not first or _is_placeholder(first):
        return None
    since_ms: int | None = None
    all_links = [(m.group(1).strip(), m.group(2).strip()) for m in _LINK_RE.finditer(first)]
    issue_num: str | None = None

    def _strip_since(txt: str) -> str:
        nonlocal since_ms
        def _repl(m: re.Match[str]) -> str:
            nonlocal since_ms
            if since_ms is None:
                since_ms = parse_timestamp_ms(m.group(1), ref_ms)
            return ""
        return re.sub(r"\s{2,}", " ", _SINCE_RE.sub(_repl, txt)).strip()

    header = _strip_since(first)
    for m in _BACKTICK_ISSUE_RE.finditer(header):
        issue_num = issue_num or m.group(1)
    header = _BACKTICK_ISSUE_RE.sub("", header)
    header = re.sub(r"\s*\[(?:issue|pr|mr|bug|ticket|单号|工单)?\s*#(\d+)\]\([^)\n]+\)\s*$", "", header, flags=re.I).strip()
    m_tr = re.search(r"\s+#(\d+)\s*$", header)
    if m_tr:
        issue_num = issue_num or m_tr.group(1)
        header = header[: m_tr.start()].strip()

    dec_id, title, inline_body = _extract_id_and_title(header)
    if not title:
        return None
    body_lines: list[str] = []
    options: list[dict[str, Any]] = []
    if inline_body:
        cleaned = _BODY_LABEL_RE.sub("", inline_body).strip()
        if cleaned:
            body_lines.append(_LINK_RE.sub(r"\1", cleaned).replace("**", "").strip())

    for sub in block[1:]:
        sub_txt = _strip_since(_ANY_BULLET_RE.sub("", sub.strip()).strip())
        if not sub_txt:
            continue
        m_ev = _EVIDENCE_RE.match(sub_txt)
        if m_ev:
            all_links.extend((m.group(1).strip(), m.group(2).strip()) for m in _LINK_RE.finditer(m_ev.group(1)))
            continue
        m_opt = _OPTIONS_RE.match(sub_txt)
        if m_opt:
            for part in re.split(r"[|｜]", m_opt.group(1)):
                opt = _parse_option_seg(part)
                if opt:
                    options.append(opt)
            continue
        sub_links = [(m.group(1).strip(), m.group(2).strip()) for m in _LINK_RE.finditer(sub_txt)]
        all_links.extend(sub_links)
        if sub_links and not re.sub(r"[|｜/,、;；\s·•]+", "", _LINK_RE.sub("", sub_txt)):
            continue
        cleaned_b = _BODY_LABEL_RE.sub("", _LINK_RE.sub(r"\1", sub_txt)).replace("**", "").strip()
        if cleaned_b:
            body_lines.append(cleaned_b)

    issue_url = ""
    evidences: list[dict[str, Any]] = []
    seen_ev: set[str] = set()
    for lbl, tgt in all_links:
        m_il = _ISSUE_LABEL_RE.match(lbl)
        if m_il:
            issue_num = issue_num or m_il.group(1)
            if m_il.group(1) == issue_num:
                if not issue_url and re.match(r"^https?://", tgt, re.I):
                    issue_url = tgt
                continue
        ev = _classify_evidence(lbl, tgt, lead_dir)
        dk = f"{ev['kind']}:{ev.get('path') or ev.get('url')}"
        if dk not in seen_ev:
            seen_ev.add(dk)
            evidences.append(ev)

    if not dec_id:
        digest = hashlib.sha256(f"{lead_name}\0{title}".encode("utf-8")).hexdigest()[:6]
        dec_id = f"D-{digest}"

    return {
        "decision_id": dec_id,
        "title": title,
        "body": "\n".join(body_lines),
        "body_lines": body_lines,
        "issue_id": f"#{issue_num}" if issue_num else "",
        "issue_url": issue_url,
        "options": options,
        "evidences": evidences,
        "raw_markdown": "\n".join(block),
        "since_ms": since_ms if since_ms is not None else fallback_ms,
        "since_source": "explicit" if since_ms is not None else "mtime",
    }


def _parse_task_block(block: list[str], ref_ms: int) -> dict[str, Any] | None:
    first = _ANY_BULLET_RE.sub("", block[0]).strip()
    if not first or _is_placeholder(first):
        return None
    raw = "\n".join(block)
    sublines = [_ANY_BULLET_RE.sub("", ln.strip()).strip() for ln in block[1:] if ln.strip() and not ln.strip().startswith("<!--")]
    am = _AGENT_RE.search(raw)
    sm = _SUMMARY_RE.search(raw)
    stm = _STARTED_RE.search(raw)
    started_ms = parse_timestamp_ms(stm.group(1), ref_ms) if stm else None
    norm_first = re.sub(r"^`(P\d+|T\d+(?:-\d+)?|D\d+)`", r"\1", first, flags=re.I)
    code, title, _ = _extract_id_and_title(norm_first)
    title = re.sub(r"`?\bagent=[A-Za-z0-9._/-]+`?(?:\s*`?\[flash\]`?)?", "", title, flags=re.I)
    title = re.sub(r"`?reports/[^\s)`\"'<>|，。；;\\]+?\.summary\.md`?", "", title)
    title = _STARTED_RE.sub("", title)
    title = re.sub(r"`?\b(?:after|blocked[_-]?by)\s*[:：][^)`]+`?", "", title, flags=re.I)
    title = re.sub(r"[（(]\s*[）)]", "", title.replace("`", "")).strip(" |｜:：·•-—–")
    refs = extract_ext_refs(raw)
    return {
        "code": code,
        "title": title or code or first,
        "ext_ref": refs[0] if refs else "",
        "agent_id": am.group(1) if am else "",
        "model_tier": "flash" if (am and am.group(2)) else "",
        "summary_path": sm.group(1) if (sm and ".." not in sm.group(1)) else "",
        "depends_on": extract_depends_on(raw),
        "sublines": [s for s in sublines if s],
        "raw_text": raw,
        "queued": bool(_QUEUED_RE.search(raw)),
        "started_at_ms": started_ms,
        "started_source": "explicit" if started_ms is not None else "unknown",
    }


def parse_legacy_state_md(text: str, lead_name: str, lead_dir: Path, fallback_ms: int, ref_ms: int | None = None) -> dict[str, Any]:
    now_val = now_ms() if ref_ms is None else ref_ms
    header, updated_at, scope, role = "", "", "", "lead"
    repos: list[str] = []
    keywords: list[str] = []
    sec_lines: dict[str, list[str]] = {"env": [], "pending": [], "in_progress": [], "key": []}
    cur_sec = ""
    for line in (text or "").splitlines():
        tr = line.strip()
        m_sec = _SECTION_RE.match(tr)
        if m_sec:
            st = m_sec.group(1).strip()
            if re.match(r"^待拍板(?:\s|$|[（(])", st):
                cur_sec = "pending"
            elif re.match(r"^环境(?:与监听)?(?:\s|$|[（(])", st):
                cur_sec = "env"
            elif re.match(r"^进行中(?:\s|$|[（(])", st):
                cur_sec = "in_progress"
            elif re.match(r"^关键决策(?:\s|$|[（(])", st):
                cur_sec = "key"
            else:
                cur_sec = "other"
            continue
        if not cur_sec:
            if m := re.match(r"^专属前缀[:：]\s*(.+)$", tr):
                header = m.group(1).strip()
            elif m := re.match(r"^更新时间[:：]\s*(.+)$", tr):
                updated_at = m.group(1).strip()
            elif m := re.match(r"^(?:[-*]\s+)?(?:\*\*)?(?:角色|role)(?:\*\*)?\s*[:：]\s*(.+)$", tr, re.I):
                if not _is_placeholder(m.group(1)):
                    role = normalize_role(m.group(1))
            elif m := re.match(r"^(?:[-*]\s+)?(?:\*\*)?(?:负责范围|scope)(?:\*\*)?\s*[:：]\s*(.+)$", tr, re.I):
                if not _is_placeholder(m.group(1)):
                    scope = _strip_wrappers(m.group(1))
            elif m := re.match(r"^(?:[-*]\s+)?(?:\*\*)?(?:适用仓库|repos)(?:\*\*)?\s*[:：]\s*(.+)$", tr, re.I):
                for part in re.split(r"[,，、;；]+", re.sub(r"（[^）]*）|\([^)]*\)", "", m.group(1))):
                    val = _strip_wrappers(part).rstrip("/")
                    if val and not _is_placeholder(val) and val not in repos:
                        repos.append(val)
            elif m := re.match(r"^(?:[-*]\s+)?(?:\*\*)?(?:关键词|keywords)(?:\*\*)?\s*[:：]\s*(.+)$", tr, re.I):
                for tok in re.split(r"[,，、/／;；\s]+", m.group(1)):
                    val = _strip_wrappers(tok)
                    if val and not _is_placeholder(val) and val.lower() not in {k.lower() for k in keywords}:
                        keywords.append(val)
        elif cur_sec in sec_lines:
            sec_lines[cur_sec].append(line)

    workspace, monitors = "", []
    for raw in sec_lines["env"]:
        content = _ANY_BULLET_RE.sub("", raw.strip()).strip()
        if not content or content.startswith("<!--"):
            continue
        if m_ws := _WS_PREFIX_RE.match(content):
            val = _strip_wrappers(m_ws.group(1))
            if val and not _is_placeholder(val) and not workspace:
                workspace = val
        elif m_mon := _MON_PREFIX_RE.match(content):
            val = _strip_wrappers(m_mon.group(1))
            if val and not _is_placeholder(val):
                monitors.append(val)
    if not repos and workspace:
        repos.append(workspace.rstrip("/"))

    decisions, used_ids = [], set()
    for blk in _group_bullets(sec_lines["pending"]):
        dec = _parse_decision_block(blk, lead_name, lead_dir, fallback_ms, now_val)
        if not dec:
            continue
        base_id, uid, suffix = dec["decision_id"], dec["decision_id"], 2
        while uid in used_ids:
            uid = f"{base_id}-{suffix}"
            suffix += 1
        used_ids.add(uid)
        dec["decision_id"] = uid
        decisions.append(dec)

    tasks = [t for blk in _group_bullets(sec_lines["in_progress"]) if (t := _parse_task_block(blk, now_val))]
    key_decisions = [
        _ANY_BULLET_RE.sub("", ln.strip()).strip()
        for ln in sec_lines["key"]
        if _TOP_BULLET_RE.match(ln) and not _is_placeholder(_ANY_BULLET_RE.sub("", ln.strip()))
    ]
    return {
        "header": header,
        "updated_at_text": updated_at,
        "scope": scope,
        "role": role,
        "repos": repos,
        "keywords": keywords,
        "workspace": workspace,
        "monitors": monitors,
        "decisions": decisions,
        "tasks": tasks,
        "key_decisions": key_decisions,
    }
