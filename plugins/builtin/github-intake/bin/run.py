#!/usr/bin/env python3
"""GitHub Issue intake and stale PR patrol plugin (`subprocess_stdio`).

Uses local `gh` CLI (overridable via `DEV_LEAD_GH_BIN` for offline testing).
Zero external dependencies — Python 3.12 standard library only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from typing import Any


def _run_gh_json(gh_bin: str, args: list[str]) -> Any:
    proc = subprocess.run(
        [gh_bin, *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip() or f"gh 退出码 {proc.returncode}"
        raise RuntimeError(f"执行 gh 失败：{err[:300]}")
    text = proc.stdout.strip()
    return json.loads(text) if text else []


def _parse_repos(config: dict[str, Any], payload: dict[str, Any], gh_bin: str) -> list[str]:
    repos: list[str] = []
    args = [str(a) for a in (payload.get("args") or [])]
    for idx, tok in enumerate(args):
        if tok == "--repo" and idx + 1 < len(args):
            repos.append(args[idx + 1].strip())
        elif tok.startswith("--repo="):
            repos.append(tok.split("=", 1)[1].strip())
    inner = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
    for raw in (inner.get("repos") or config.get("repos") or []):
        if isinstance(raw, str) and raw.strip():
            repos.append(raw.strip())
    env_repos = os.environ.get("DEV_LEAD_GITHUB_REPOS", "").strip()
    if env_repos:
        repos.extend(r.strip() for r in env_repos.split(",") if r.strip())
    if not repos:
        try:
            info = _run_gh_json(gh_bin, ["repo", "view", "--json", "nameWithOwner"])
            if isinstance(info, dict) and info.get("nameWithOwner"):
                repos.append(str(info["nameWithOwner"]).strip())
        except Exception:
            pass
    return list(dict.fromkeys(r for r in repos if "/" in r))


def _hours_since(iso_text: str, now_dt: datetime) -> float:
    raw = str(iso_text or "").strip()
    if not raw:
        return 0.0
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (now_dt - dt).total_seconds() / 3600.0)
    except ValueError:
        return 0.0


def _collect_stale_prs(gh_bin: str, repos: list[str], stale_hours: int) -> list[dict[str, Any]]:
    now_dt = datetime.now(timezone.utc)
    stale: list[dict[str, Any]] = []
    for repo in repos:
        prs = _run_gh_json(
            gh_bin,
            ["pr", "list", "--repo", repo, "--state", "open", "--json", "number,title,url,updatedAt,author"],
        )
        if not isinstance(prs, list):
            continue
        for pr in prs:
            if not isinstance(pr, dict):
                continue
            age_h = _hours_since(str(pr.get("updatedAt") or ""), now_dt)
            if age_h >= stale_hours:
                author = pr.get("author")
                login = author.get("login", "") if isinstance(author, dict) else str(author or "")
                stale.append({
                    "repo": repo,
                    "number": pr.get("number"),
                    "label": f"{repo}#{pr.get('number')} {pr.get('title', '')}".strip(),
                    "meta": f"已滞留 {int(age_h)}h" + (f" · @{login}" if login else ""),
                    "ageHours": round(age_h, 1),
                    "severity": "danger" if age_h >= stale_hours * 2 else "warn",
                    "url": str(pr.get("url") or ""),
                })
    stale.sort(key=lambda item: item["ageHours"], reverse=True)
    return stale


def _collect_assigned_issues(gh_bin: str, repos: list[str], target_lead: str = "") -> list[dict[str, Any]]:
    intake_items: list[dict[str, Any]] = []
    for repo in repos:
        issues = _run_gh_json(
            gh_bin,
            ["issue", "list", "--repo", repo, "--assignee", "@me", "--state", "open", "--json", "number,title,url,body"],
        )
        if not isinstance(issues, list):
            continue
        for iss in issues:
            if not isinstance(iss, dict) or not iss.get("number"):
                continue
            num = int(iss["number"])
            url = str(iss.get("url") or "").strip()
            body = str(iss.get("body") or "").strip()
            summary_body = f"{url}\n{body}".strip()[:400] if url else body[:400]
            entry: dict[str, Any] = {
                "extRef": f"github:{repo.lower()}#{num}",
                "title": str(iss.get("title") or f"Issue #{num}").strip(),
                "body": summary_body,
                "source": "github",
                "meta": {"repo": repo, "number": num, "url": url},
            }
            if target_lead:
                entry["targetLead"] = target_lead
            intake_items.append(entry)
    return intake_items


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    op = str(req.get("operation") or "cli.github-sync")
    config = req.get("config") if isinstance(req.get("config"), dict) else {}
    payload = req.get("payload") if isinstance(req.get("payload"), dict) else {}
    gh_bin = os.environ.get("DEV_LEAD_GH_BIN", "").strip() or "gh"

    raw_stale = os.environ.get("DEV_LEAD_STALE_PR_HOURS", "").strip()
    stale_hours = int(raw_stale) if raw_stale.isdigit() else max(1, int(config.get("staleHours") or 24))
    repos = _parse_repos(config, payload, gh_bin)

    target_lead = ""
    raw_args = [str(a) for a in (payload.get("args") or [])]
    for idx, tok in enumerate(raw_args):
        if tok == "--lead" and idx + 1 < len(raw_args):
            target_lead = raw_args[idx + 1].strip()
        elif tok.startswith("--lead="):
            target_lead = tok.split("=", 1)[1].strip()

    effects: dict[str, Any] = {}
    intake_items: list[dict[str, Any]] = []
    if op in ("cli.github-sync", "panel.action", "intake.pull"):
        intake_items = _collect_assigned_issues(gh_bin, repos, target_lead=target_lead)
        if intake_items:
            effects["intake"] = intake_items

    stale_prs = _collect_stale_prs(gh_bin, repos, stale_hours) if repos else []
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if stale_prs:
        fallback = "；".join(f"{p['label']}（{p['meta']}）" for p in stale_prs[:3])
        card_title = f"GitHub 滞留 PR ({len(stale_prs)})"
        severity = "warn"
    else:
        fallback = f"已巡检 {len(repos)} 个仓库，当前无超过 {stale_hours}h 的滞留 PR。"
        card_title = "GitHub PR 状态正常"
        severity = "info"

    effects["uiSlots"] = [
        {
            "slot": "overview_card",
            "cardId": "github-stale-prs",
            "schemaVersion": 1,
            "kind": "alert_list",
            "title": card_title,
            "fallbackText": fallback,
            "severity": severity,
            "ttlSec": 3600,
            "data": {"repos": repos, "staleHours": stale_hours, "items": stale_prs[:10], "syncedAt": now_iso},
        }
    ]
    effects["kvPut"] = [
        {
            "key": "last_sync",
            "schemaVersion": 1,
            "value": {
                "repos": repos, "fetchedIssues": len(intake_items),
                "stalePrCount": len(stale_prs), "syncedAt": now_iso,
            },
        }
    ]
    return {
        "protocolVersion": "1.0",
        "ok": True,
        "result": {
            "operation": op,
            "repos": repos,
            "fetchedIssues": len(intake_items),
            "stalePrCount": len(stale_prs),
            "stalePrs": stale_prs,
            "summary": f"同步 {len(intake_items)} 条 Issue，发现 {len(stale_prs)} 条滞留 PR。",
        },
        "effects": effects,
    }


def main() -> int:
    for s in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8", errors="replace")
    raw = sys.stdin.read()
    req = json.loads(raw) if raw.strip() else {}
    print(json.dumps(handle_request(req if isinstance(req, dict) else {}), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
