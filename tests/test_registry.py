"""Tests for `core/router.py` progressive routing, meta-lead directory, `intake`, `handoff`, and `dispatch`."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK_PATH = REPO_ROOT / "hooks" / "dev-lead-hook.py"
CLI_PATH = REPO_ROOT / "runtime" / "cli.py"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import core  # noqa: E402
import runtime  # noqa: E402


def _load_hook_module():
    spec = importlib.util.spec_from_file_location("dev_lead_hook_router_test", HOOK_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _append_jsonl(path: Path, entry: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


class CoreRouterAndDirectoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "dev-lead"
        self.hook = _load_hook_module()

        conn = core.open_db(self.home)
        try:
            core.upsert_instance(
                conn, self.home, "frontend",
                scope="前端转存与上传链路，处理 413 与分片重试",
                repos=["/workspace/webapp-frontend"],
                keywords=["转存", "上传", "413", "OSS"],
                workspace="/workspace/webapp-frontend",
            )
            core.claim_owner(conn, self.home, "frontend", "conv-fe-1", harness="claude", cwd="/workspace/webapp-frontend")
            core.create_decision(conn, self.home, "frontend", "大文件转存超限提示改造", decision_id="P1", body="用户反馈大文件上传超限时错误提示不清晰，请确认改造方案", allow_freeform=True)
            core.create_task(conn, self.home, "frontend", "排查 413 超限", code="T1-1", agent_id="ag-1", summary_path="reports/T1-1.summary.md")

            core.upsert_instance(
                conn, self.home, "backend",
                scope="后端支付与对账网关",
                repos=["/workspace/api-server"],
                keywords=["支付", "ci"],
                workspace="/workspace/api-server",
            )
            core.claim_owner(conn, self.home, "backend", "conv-be-1", harness="antigravity", cwd="/workspace/api-server")

            core.upsert_instance(
                conn, self.home, "director",
                role="meta",
                scope="全局总管（跨端协调与监控）",
                workspace="/workspace",
            )
            core.claim_owner(conn, self.home, "director", "conv-meta-1", harness="antigravity", cwd="/workspace")
        finally:
            conn.close()

        # Drop T1-1.summary.md so Watchdog flags alert_count == 1 for `frontend`.
        summary_file = self.home / "frontend" / "reports" / "T1-1.summary.md"
        summary_file.parent.mkdir(parents=True, exist_ok=True)
        summary_file.write_text("结论：已定位 413 根因\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_list_lead_directory_and_compact_meta_formatting(self) -> None:
        conn = core.open_db(self.home)
        try:
            directory = core.list_lead_directory(conn, self.home)
        finally:
            conn.close()

        by_name = {d["name"]: d for d in directory}
        self.assertEqual(set(by_name.keys()), {"frontend", "backend", "director"})
        self.assertEqual(by_name["frontend"]["harness"], "claude")
        self.assertEqual(by_name["frontend"]["pending_count"], 1)
        self.assertEqual(by_name["frontend"]["in_progress_count"], 1)
        self.assertEqual(by_name["frontend"]["alert_count"], 1)
        self.assertEqual(by_name["director"]["role"], "meta")

        compact = core.format_compact_directory(directory, exclude_lead="backend")
        self.assertEqual(len(compact.splitlines()), 2)
        self.assertIn("`frontend`", compact)
        self.assertNotIn("`backend`", compact)

        capped = core.format_compact_directory(directory, max_entries=1)
        self.assertEqual(len(capped.splitlines()), 2)
        self.assertIn("其余 2 个大管家已省略", capped)

        meta_dir = core.format_meta_directory(directory, exclude_lead="director")
        self.assertIn("harness：claude", meta_dir)
        self.assertIn("告警 1", meta_dir)
        self.assertNotIn("`director`", meta_dir)

    def test_match_leads_ranking_prefix_guard_and_word_boundary(self) -> None:
        # 1. Subdirectory repo (+50) + keywords (+20*2) with include_meta=False excludes meta-lead `director`
        res_sub = core.match_leads(
            self.home,
            query_text="/dev-lead 帮我查转存 413 报错",
            cwd="/workspace/webapp-frontend/src/upload",
            include_meta=False,
        )
        self.assertEqual([c["name"] for c in res_sub], ["frontend"])
        self.assertEqual(res_sub[0]["score"], 90)
        self.assertEqual(res_sub[0]["matched_reasons"], ["repo", "keyword:转存", "keyword:413"])

        # 2. Sibling directory prefix `/workspace/webapp-frontend-v2` must NOT match `/workspace/webapp-frontend`
        self.assertEqual(
            core.match_leads(self.home, query_text="", cwd="/workspace/webapp-frontend-v2", include_meta=False),
            [],
        )

        # 3. ASCII word boundary: `ci` must NOT match `special`; `OSS` matches case-insensitively
        res_kw = core.match_leads(self.home, query_text="check special oss upload", cwd="/tmp")
        self.assertEqual([c["name"] for c in res_kw], ["frontend"])
        self.assertEqual(res_kw[0]["matched_reasons"], ["keyword:OSS"])

        # 4. Name (+25) + scope fragment (+10) ranking
        res_rank = core.match_leads(self.home, query_text="/dev-lead 让 backend 看下对账和上传链路", cwd="/tmp")
        self.assertEqual([c["name"] for c in res_rank], ["backend", "frontend"])
        self.assertEqual(res_rank[0]["score"], 35)
        self.assertGreater(res_rank[0]["score"], res_rank[1]["score"])

    def test_intake_handoff_and_dispatch_anti_collision(self) -> None:
        # 1. Single Ingress `intake` auto-routes by keyword/cwd and deduplicates active `ext_ref`.
        r1 = runtime.intake(
            self.home,
            "https://github.com/acme/web/issues/413",
            "修复分片上传 413 报错",
            body="大文件转存触发 413",
            source="github_webhook",
            cwd="/workspace/webapp-frontend",
        )
        self.assertTrue(r1["ok"])
        self.assertFalse(r1["deduped"])
        self.assertEqual(r1["owner_lead"], "frontend")
        self.assertEqual(r1["ext_ref"], "github:acme/web#413")

        r_dup = runtime.intake(self.home, "github:acme/web#413", "重复工单", target_lead="backend")
        self.assertTrue(r_dup["ok"])
        self.assertTrue(r_dup["deduped"])
        self.assertEqual(r_dup["owner_lead"], "frontend")

        # 2. Meta `dispatch_to_lead` blocks collision when `ext_ref` is actively owned by another lead.
        col = runtime.dispatch_to_lead(
            self.home, "director", "backend", "让后端接手 413", ext_ref="github:acme/web#413"
        )
        self.assertFalse(col["ok"])
        self.assertTrue(col["collision"])
        self.assertEqual(col["owner_lead"], "frontend")
        self.assertIn("handoff", col["error"])

        # 3. Transactional `handoff` transfers active task cleanly from `frontend` to `backend`.
        ho = runtime.handoff(self.home, "github:acme/web#413", "frontend", "backend", note="根因在服务端网关限流")
        self.assertTrue(ho["ok"])
        self.assertEqual((ho["from_lead"], ho["to_lead"]), ("frontend", "backend"))

        conn = core.open_db(self.home)
        try:
            active = core.get_active_task_by_ext_ref(conn, "github:acme/web#413")
            self.assertIsNotNone(active)
            self.assertEqual(active["lead_name"], "backend")
            be_events = [e["type"] for e in core.list_events(conn, "backend", limit=10)]
            fe_events = [e["type"] for e in core.list_events(conn, "frontend", limit=10)]
            self.assertIn("task_handed_off_in", be_events)
            self.assertIn("task_handed_off_out", fe_events)
        finally:
            conn.close()

        # 4. Meta `dispatch_to_lead` for a fresh work item delivers via SQLite inbox + audit event.
        disp = runtime.dispatch_to_lead(
            self.home,
            "director",
            "backend",
            "支付对账并发锁优化",
            body="补齐幂等测试",
            ext_ref="github:acme/api#88",
            depends_on=["T1-1"],
        )
        self.assertTrue(disp["ok"])
        self.assertFalse(disp["collision"])

        # CLI smoke check for `core/cli.py intake` & `dispatch`
        cli_proc = subprocess.run(
            [
                sys.executable, str(CLI_PATH), "--home", str(self.home),
                "intake", "--ext-ref", "github:acme/api#88", "--title", "cli duplicate check",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        cli_res = json.loads(cli_proc.stdout)
        self.assertTrue(cli_res["ok"])
        self.assertTrue(cli_res["deduped"])
        self.assertEqual(cli_res["owner_lead"], "backend")

    def test_hook_progressive_picker_meta_mode_and_dispatch_delivery(self) -> None:
        # 1. Bare `/dev-lead` with natural language routes via DB directory without leaking private task body.
        res_pick = self.hook.process_hook_payload(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-picker-1",
                "artifactDirectoryPath": str(self.root / "art-picker"),
                "lastUserInput": "/dev-lead 帮我查下 413 转存报错",
                "cwd": "/workspace/webapp-frontend/packages/web",
            },
            home=self.home,
        )
        pick_msg = res_pick["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[渐进式路由推荐]", pick_msg)
        self.assertIn("/dev-lead frontend", pick_msg)
        self.assertNotIn("大文件转存超限提示改造", pick_msg)

        # 2. `/dev-lead --role meta boss` creates L1 Meta-Lead pointing to `core/cli.py ... dispatch`.
        tr_meta = self.root / "art-meta" / "t.jsonl"
        _append_jsonl(tr_meta, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead --role meta boss"})
        res_meta = self.hook.process_hook_payload(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-boss-1",
                "artifactDirectoryPath": str(self.root / "art-meta"),
                "transcriptPath": str(tr_meta),
                "lastUserInput": "/dev-lead --role meta boss",
                "cwd": "/workspace",
            },
            home=self.home,
        )
        meta_msg = res_meta["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("role=meta", meta_msg)
        self.assertIn("[总管全局名录（L1 渐进式注册表）]", meta_msg)
        self.assertIn("core/cli.py", meta_msg)
        self.assertIn("dispatch --from boss --to <lead>", meta_msg)
        self.assertNotIn("hooks/registry.py", meta_msg)

        # 3. Meta dispatches to `backend`, and `backend` owner consumes it atomically on next turn.
        runtime.dispatch_to_lead(self.home, "boss", "backend", "修复对账超时", body="限 2 小时内定位")
        tr_be = self.root / "art-be" / "t.jsonl"
        res_be = self.hook.process_hook_payload(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-be-1",
                "artifactDirectoryPath": str(self.root / "art-be"),
                "transcriptPath": str(tr_be),
                "lastUserInput": "查看状态",
                "cwd": "/workspace/api-server",
            },
            home=self.home,
        )
        all_text = "\n".join(s["systemMessage"]["systemMessage"] for s in res_be["injectSteps"])
        self.assertIn("[dev-lead 总管派单]", all_text)
        self.assertIn("修复对账超时", all_text)

        # Next normal turn does not replay the consumed dispatch.
        _append_jsonl(tr_be, {"step_index": 2, "type": "USER_INPUT", "content": "继续"})
        res_be2 = self.hook.process_hook_payload(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-be-1",
                "artifactDirectoryPath": str(self.root / "art-be"),
                "transcriptPath": str(tr_be),
                "lastUserInput": "继续",
                "cwd": "/workspace/api-server",
            },
            home=self.home,
        )
        self.assertEqual(res_be2, {})


if __name__ == "__main__":
    unittest.main()
