"""Unit and integration tests for hooks/registry.py and progressive routing in hooks/dev-lead-hook.py."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

HOOKS_DIR = Path(__file__).resolve().parent.parent / "hooks"
HOOK_PATH = HOOKS_DIR / "dev-lead-hook.py"
REGISTRY_PATH = HOOKS_DIR / "registry.py"

if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))

import registry as reg  # noqa: E402


def _load_hook_module():
    spec = importlib.util.spec_from_file_location("dev_lead_hook_reg_test", HOOK_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _append_jsonl(path: Path, entry: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


class ProgressiveRegistryUnitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "dev-lead"
        self.hook = _load_hook_module()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_parse_scope_card_explicit_and_aliases(self) -> None:
        state_cn = (
            "# frontend\n\n"
            "专属前缀：> 🐱：测试猫语\n"
            "负责范围：前端转存与上传链路，处理 413 与分片重试\n"
            "适用仓库：`/workspace/webapp-frontend`（分支 main）、/workspace/shared-sdk; /workspace/upload-kit/\n"
            "关键词：转存, 上传、413 / OSS  oss  转存\n"
            "更新时间：2026-12-25 10:00\n\n"
            "## 环境与监听\n"
            "- 工作目录：/workspace/ignored-fallback\n"
            "## 进行中\n"
            "- scope: body text must not override top header\n"
        )
        card = reg.parse_scope_card(state_cn)
        self.assertEqual(card["scope"], "前端转存与上传链路，处理 413 与分片重试")
        self.assertEqual(
            card["repos"],
            ["/workspace/webapp-frontend", "/workspace/shared-sdk", "/workspace/upload-kit"],
        )
        self.assertEqual(card["keywords"], ["转存", "上传", "413", "OSS"])

        state_en = (
            "# api-gateway\n\n"
            "- **scope**: Auth & billing API gateway\n"
            "- repos: /srv/api-gw, /srv/billing-sdk (main)\n"
            "- **keywords**: OAuth, JWT / billing\n"
        )
        card_en = reg.parse_scope_card(state_en)
        self.assertEqual(card_en["scope"], "Auth & billing API gateway")
        self.assertEqual(card_en["repos"], ["/srv/api-gw", "/srv/billing-sdk"])
        self.assertEqual(card_en["keywords"], ["OAuth", "JWT", "billing"])

    def test_parse_scope_card_legacy_workdir_fallback_and_placeholders(self) -> None:
        # Legacy instance with no 负责范围/适用仓库/关键词 falls back to ## 环境与监听 -> 工作目录
        legacy_state = (
            "# legacy-service\n\n"
            "专属前缀：> 🐱：老实例\n"
            "更新时间：2026-12-20 09:00\n\n"
            "## 环境与监听\n"
            "- 工作目录：/home/antigravity/workspace/legacy-repo（分支 main）\n"
            "- 当前监听：（无）\n"
        )
        card_legacy = reg.parse_scope_card(legacy_state)
        self.assertEqual(card_legacy["scope"], "")
        self.assertEqual(card_legacy["repos"], ["/home/antigravity/workspace/legacy-repo"])
        self.assertEqual(card_legacy["keywords"], [])

        # Fresh build_state_template filters placeholder scope/keywords while keeping workdir repo
        fresh_state = self.hook.build_state_template("fresh-lead", "/workspace/fresh-app")
        self.assertIn("负责范围：（待补充，一句说明本大管家职责边界）", fresh_state)
        self.assertIn("关键词：（可选，逗号分隔）", fresh_state)
        card_fresh = reg.parse_scope_card(fresh_state)
        self.assertEqual(card_fresh["scope"], "")
        self.assertEqual(card_fresh["keywords"], [])
        self.assertEqual(card_fresh["repos"], ["/workspace/fresh-app"])

        # Template with empty cwd also filters placeholder workdir
        empty_cwd_state = self.hook.build_state_template("no-cwd", "")
        self.assertEqual(
            reg.parse_scope_card(empty_cwd_state),
            {"role": "lead", "scope": "", "repos": [], "keywords": []},
        )

        # Various placeholder spellings are ignored
        noisy_placeholder = (
            "# p\n"
            "负责范围：待补充\n"
            "适用仓库：（暂无）\n"
            "关键词：可选，逗号分隔\n"
            "## 环境与监听\n"
            "- 工作目录：N/A\n"
        )
        self.assertEqual(
            reg.parse_scope_card(noisy_placeholder),
            {"role": "lead", "scope": "", "repos": [], "keywords": []},
        )

        # Explicit meta role (CN and EN aliases)
        self.assertEqual(reg.parse_scope_card("# dir\n角色：meta\n")["role"], "meta")
        self.assertEqual(reg.parse_scope_card("# dir\n- **role**: meta (总管)\n")["role"], "meta")
        self.assertEqual(reg.parse_scope_card("# dir\n角色：lead\n")["role"], "lead")

    def test_rebuild_registry_permissions_counts_and_harness(self) -> None:
        fe_dir = self.home / "frontend"
        fe_reports = fe_dir / "reports"
        fe_reports.mkdir(parents=True, exist_ok=True)
        stale_started = (datetime.now() - timedelta(minutes=45)).strftime("%Y-%m-%d %H:%M")
        (fe_dir / "state.md").write_text(
            "# frontend\n\n"
            "负责范围：前端转存与上传链路\n"
            "适用仓库：/workspace/webapp-frontend\n"
            "关键词：转存, 上传, 413\n\n"
            "## 待拍板\n"
            "- **P1 · 修复大文件转存的超限提示？** `since:2026-12-24 19:15`\n"
            "  - 背景：直传入口已有校验，转存入口漏校验。\n"
            "  - 证据：[详报](reports/T3-1.md)\n"
            "  - 选项：★ 修复并重发 PR | 暂不修改\n\n"
            "## 进行中\n"
            "- T1-1：排查 413 超限 | `agent=ag-1` | `reports/T1-1.summary.md`\n"
            "  - 备注：复现中\n"
            f"- T2-1：停滞单测 | `agent=ag-2 [flash]` | `started:{stale_started}`\n",
            encoding="utf-8",
        )
        # T1-1 summary already on disk (ready_to_collect) + T2-1 stalled >= 25m -> alert_count == 2
        (fe_reports / "T1-1.summary.md").write_text("结论：已定位\n", encoding="utf-8")
        (fe_dir / ".owner").write_text("conv-fe-1234\n", encoding="utf-8")
        (fe_dir / ".owner.json").write_text(
            json.dumps(
                {
                    "conversationId": "conv-fe-1234",
                    "harness": "claude",
                    "cwd": "/workspace/webapp-frontend",
                    "updatedAt": "2026-12-25T02:00:00Z",
                }
            ),
            encoding="utf-8",
        )

        # Second instance without .owner.json -> harness falls back to 'antigravity'
        legacy_dir = self.home / "legacy-ops"
        legacy_dir.mkdir(parents=True, exist_ok=True)
        (legacy_dir / "state.md").write_text(
            "# legacy-ops\n\n"
            "## 环境与监听\n"
            "- 工作目录：/srv/ops-tools（分支 prod）\n\n"
            "## 待拍板\n"
            "- （无）\n\n"
            "## 进行中\n"
            "- 暂无\n",
            encoding="utf-8",
        )
        (legacy_dir / ".owner").write_text("conv-ops-9999\n", encoding="utf-8")

        built = reg.rebuild_registry(self.home)
        reg_path = self.home / "registry.json"
        self.assertTrue(reg_path.is_file())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(reg_path.stat().st_mode), 0o600)

        on_disk = json.loads(reg_path.read_text(encoding="utf-8"))
        self.assertEqual(built["leads"], on_disk["leads"])
        by_name = {item["name"]: item for item in on_disk["leads"]}
        self.assertEqual(set(by_name.keys()), {"frontend", "legacy-ops"})

        expected_keys = {
            "name",
            "role",
            "scope",
            "repos",
            "keywords",
            "harness",
            "owner",
            "pending_count",
            "in_progress_count",
            "alert_count",
            "updated_at",
        }
        for item in by_name.values():
            self.assertEqual(set(item.keys()), expected_keys)
            self.assertTrue(item["updated_at"].endswith("Z"))

        fe = by_name["frontend"]
        self.assertEqual(fe["role"], "lead")
        self.assertEqual(fe["scope"], "前端转存与上传链路")
        self.assertEqual(fe["repos"], ["/workspace/webapp-frontend"])
        self.assertEqual(fe["keywords"], ["转存", "上传", "413"])
        self.assertEqual(fe["harness"], "claude")
        self.assertEqual(fe["owner"], "conv-fe-1234")
        self.assertEqual(fe["pending_count"], 1)
        self.assertEqual(fe["in_progress_count"], 2)
        self.assertEqual(fe["alert_count"], 2)

        ops = by_name["legacy-ops"]
        self.assertEqual(ops["role"], "lead")
        self.assertEqual(ops["scope"], "")
        self.assertEqual(ops["repos"], ["/srv/ops-tools"])
        self.assertEqual(ops["harness"], "antigravity")
        self.assertEqual(ops["owner"], "conv-ops-9999")
        self.assertEqual(ops["pending_count"], 0)
        self.assertEqual(ops["in_progress_count"], 0)
        self.assertEqual(ops["alert_count"], 0)

        # Direct state.md edit is picked up immediately by load_or_rebuild_registry
        (legacy_dir / "state.md").write_text(
            "# legacy-ops\n\n角色：meta\n负责范围：运维告警与发布流水线\n\n## 待拍板\n- P1：升级镜像\n",
            encoding="utf-8",
        )
        refreshed = reg.load_or_rebuild_registry(self.home)
        refreshed_ops = {i["name"]: i for i in refreshed["leads"]}["legacy-ops"]
        self.assertEqual(refreshed_ops["role"], "meta")
        self.assertEqual(refreshed_ops["scope"], "运维告警与发布流水线")
        self.assertEqual(refreshed_ops["pending_count"], 1)

    def test_match_leads_cwd_keywords_name_and_scope_ranking(self) -> None:
        registry_data = {
            "version": 1,
            "generated_at": "2026-12-25T03:00:00Z",
            "leads": [
                {
                    "name": "frontend",
                    "scope": "前端转存与上传链路",
                    "repos": ["/workspace/webapp-frontend"],
                    "keywords": ["转存", "上传", "413", "OSS"],
                    "harness": "antigravity",
                    "owner": "conv-fe",
                    "pending_count": 1,
                    "in_progress_count": 2,
                    "updated_at": "2026-12-25T03:00:00Z",
                },
                {
                    "name": "backend",
                    "scope": "后端支付与对账网关",
                    "repos": ["/workspace/api-server"],
                    "keywords": ["支付", "ci"],
                    "harness": "antigravity",
                    "owner": "conv-be",
                    "pending_count": 0,
                    "in_progress_count": 1,
                    "updated_at": "2026-12-25T03:00:00Z",
                },
                {
                    "name": "dev-lead",
                    "scope": "大管家自身核心框架与钩子",
                    "repos": ["/workspace/dev-lead"],
                    "keywords": ["hook"],
                    "harness": "antigravity",
                    "owner": "conv-dl",
                    "pending_count": 0,
                    "in_progress_count": 0,
                    "updated_at": "2026-12-25T03:00:00Z",
                },
            ],
        }

        # 1. cwd subdirectory (+50) + keyword (+20) beats keyword-only and does NOT match sibling prefix
        res_sub = reg.match_leads(
            registry_data,
            query_text="/dev-lead 帮我查转存 413 报错",
            cwd="/workspace/webapp-frontend/src/upload",
        )
        self.assertEqual([c["name"] for c in res_sub], ["frontend"])
        self.assertEqual(res_sub[0]["score"], 90)  # +50 repo +20 转存 +20 413
        self.assertEqual(res_sub[0]["matched_reasons"], ["repo", "keyword:转存", "keyword:413"])

        # Sibling directory prefix `/workspace/webapp-frontend-v2` must NOT match `/workspace/webapp-frontend`
        res_prefix_guard = reg.match_leads(registry_data, query_text="", cwd="/workspace/webapp-frontend-v2")
        self.assertEqual(res_prefix_guard, [])

        # 2. Case-insensitive keyword + ASCII word-boundary guard (`ci` must NOT match `special`)
        res_kw = reg.match_leads(registry_data, query_text="check special oss upload", cwd="/tmp")
        self.assertEqual([c["name"] for c in res_kw], ["frontend"])
        self.assertEqual(res_kw[0]["matched_reasons"], ["keyword:OSS"])
        self.assertEqual(res_kw[0]["score"], 20)

        # 3. Name (+25) vs scope fragment (+10) ranking, and `/dev-lead` command prefix stripped
        res_rank = reg.match_leads(
            registry_data,
            query_text="/dev-lead 让 backend 看一下对账和上传链路",
            cwd="/tmp",
        )
        self.assertEqual([c["name"] for c in res_rank], ["backend", "frontend"])
        # backend: name:backend (+25) + scope:对账 (+10) = 35
        self.assertEqual(res_rank[0]["score"], 35)
        self.assertIn("name:backend", res_rank[0]["matched_reasons"])
        self.assertIn("scope:对账", res_rank[0]["matched_reasons"])
        # frontend: keyword:上传 (+20) + scope:链路 (+10) = 30
        self.assertEqual(res_rank[1]["score"], 30)
        self.assertIn("keyword:上传", res_rank[1]["matched_reasons"])
        # dev-lead command prefix must NOT match instance named `dev-lead`
        self.assertNotIn("dev-lead", [c["name"] for c in res_rank])

        # 4. Pure repo match beats name match (+50 > +25)
        res_repo_wins = reg.match_leads(
            registry_data,
            query_text="看看 backend 进度",
            cwd="/workspace/webapp-frontend/packages/web",
        )
        self.assertEqual([c["name"] for c in res_repo_wins], ["frontend", "backend"])
        self.assertEqual(res_repo_wins[0]["score"], 50)
        self.assertEqual(res_repo_wins[1]["score"], 25)

    def test_format_compact_directory(self) -> None:
        registry_data = {
            "version": 1,
            "generated_at": "2026-12-25T03:00:00Z",
            "leads": [
                {
                    "name": "frontend",
                    "scope": "前端转存与上传链路",
                    "repos": ["/workspace/webapp-frontend"],
                    "keywords": ["转存", "上传"],
                    "harness": "antigravity",
                    "owner": "conv-fe",
                    "pending_count": 1,
                    "in_progress_count": 2,
                    "updated_at": "2026-12-25T03:00:00Z",
                },
                {
                    "name": "backend",
                    "scope": "后端支付服务",
                    "repos": ["/workspace/api-server"],
                    "keywords": [],
                    "harness": "claude",
                    "owner": "conv-be",
                    "pending_count": 0,
                    "in_progress_count": 0,
                    "updated_at": "2026-12-25T03:00:00Z",
                },
            ],
        }
        line_only_fe = reg.format_compact_directory(registry_data, exclude_lead="backend")
        self.assertEqual(
            line_only_fe,
            "- `frontend`（负责：前端转存与上传链路 | 仓库：/workspace/webapp-frontend | 关键词：转存, 上传 | 待拍板 1 / 在途 2）",
        )
        self.assertEqual(len(line_only_fe.splitlines()), 1)

        # Single-lead excluded -> empty string
        single = {"version": 1, "leads": [registry_data["leads"][0]]}
        self.assertEqual(reg.format_compact_directory(single, exclude_lead="frontend"), "")

        # max_entries truncation appends concise overflow line
        capped = reg.format_compact_directory(registry_data, max_entries=1)
        self.assertEqual(len(capped.splitlines()), 2)
        self.assertIn("其余 1 个大管家已省略", capped)


class ProgressiveRegistryHookIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "dev-lead"
        self.art_picker = self.root / "brain-picker"
        self.art_be = self.root / "brain-be"
        self.transcript_picker = self.art_picker / ".system_generated" / "logs" / "transcript.jsonl"
        self.transcript_be = self.art_be / ".system_generated" / "logs" / "transcript.jsonl"
        self.hook = _load_hook_module()

        # Seed two instances with distinct scopes and private body details that MUST NOT leak cross-lead.
        (self.home / "preferences.md").parent.mkdir(parents=True, exist_ok=True)
        (self.home / "preferences.md").write_text("# prefs\n", encoding="utf-8")

        fe_dir = self.home / "frontend"
        fe_dir.mkdir(parents=True, exist_ok=True)
        (fe_dir / "state.md").write_text(
            "# frontend\n\n"
            "专属前缀：> 🐱：前端喵\n"
            "负责范围：前端转存与上传链路\n"
            "适用仓库：/workspace/webapp-frontend\n"
            "关键词：转存, 上传, 413\n\n"
            "## 待拍板\n"
            "- P1：SECRET_FRONTEND_DECISION_XYZ\n\n"
            "## 进行中\n"
            "- T9-1：SECRET_FRONTEND_TASK_999 | `agent=ag-fe`\n\n"
            "## 关键决策\n"
            "- SECRET_FRONTEND_KEY_DECISION\n",
            encoding="utf-8",
        )
        (fe_dir / ".owner").write_text("conv-fe-0001\n", encoding="utf-8")

        be_dir = self.home / "backend"
        be_dir.mkdir(parents=True, exist_ok=True)
        (be_dir / "state.md").write_text(
            "# backend\n\n"
            "专属前缀：> 🐱：后端喵\n"
            "负责范围：后端支付与鉴权服务\n"
            "适用仓库：/workspace/api-server\n"
            "关键词：支付, 鉴权\n\n"
            "## 待拍板\n"
            "- P1：SECRET_BACKEND_DECISION_ABC\n\n"
            "## 进行中\n"
            "- （无）\n",
            encoding="utf-8",
        )
        (be_dir / ".owner").write_text("conv-be-0001\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_l1_natural_language_routing_and_l2_sibling_directory_isolation(self) -> None:
        # 1. Unbound session sends `/dev-lead 帮我查转存 413 报错` -> L1 picker highlights `[渐进式路由推荐]` -> `frontend`
        _append_jsonl(
            self.transcript_picker,
            {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead 帮我查转存 413 报错"},
        )
        res_picker = self.hook.handle_pre_invocation(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-pick-1",
                "artifactDirectoryPath": str(self.art_picker),
                "transcriptPath": str(self.transcript_picker),
                "lastUserInput": "/dev-lead 帮我查转存 413 报错",
                "cwd": "/tmp/neutral",
            },
            home=self.home,
        )
        self.assertEqual(len(res_picker.get("injectSteps", [])), 1)
        picker_msg = res_picker["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[渐进式路由推荐]", picker_msg)
        self.assertIn("优先推荐 `/dev-lead frontend`", picker_msg)
        self.assertIn("前端转存与上传链路", picker_msg)
        self.assertIn("keyword:转存", picker_msg)
        self.assertIn("keyword:413", picker_msg)
        self.assertIn("后端支付与鉴权服务", picker_msg)
        # L1 MUST NOT leak full state.md body details of any lead
        self.assertNotIn("SECRET_FRONTEND_DECISION_XYZ", picker_msg)
        self.assertNotIn("SECRET_FRONTEND_TASK_999", picker_msg)
        self.assertNotIn("SECRET_BACKEND_DECISION_ABC", picker_msg)
        # Must NOT create bogus natural-language instance
        self.assertFalse((self.home / "帮我查转存").exists())

        # 2. Bare `/dev-lead` inside backend repo subdirectory recommends `backend` via `repo`
        art_cwd = self.root / "brain-cwd"
        tr_cwd = art_cwd / ".system_generated" / "logs" / "transcript.jsonl"
        _append_jsonl(tr_cwd, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead"})
        res_cwd = self.hook.handle_pre_invocation(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-pick-2",
                "artifactDirectoryPath": str(art_cwd),
                "transcriptPath": str(tr_cwd),
                "lastUserInput": "/dev-lead",
                "cwd": "/workspace/api-server/internal/pay",
            },
            home=self.home,
        )
        cwd_msg = res_cwd["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[渐进式路由推荐]", cwd_msg)
        self.assertIn("优先推荐 `/dev-lead backend`", cwd_msg)
        self.assertIn("命中：repo", cwd_msg)

        # 3. Taking over `backend` injects L2 compact sibling directory for `frontend` WITHOUT leaking frontend state details
        _append_jsonl(self.transcript_be, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead backend"})
        res_be = self.hook.handle_pre_invocation(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-be-new",
                "artifactDirectoryPath": str(self.art_be),
                "transcriptPath": str(self.transcript_be),
                "lastUserInput": "/dev-lead backend",
                "cwd": "/workspace/api-server",
            },
            home=self.home,
        )
        be_msg = res_be["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("实例=backend", be_msg)
        self.assertIn("SECRET_BACKEND_DECISION_ABC", be_msg)
        self.assertIn(
            "[其他大管家名录（渐进式索引，严禁读取对方 state.md；若用户需求明显落入对方职责，提示跨管家转交）]",
            be_msg,
        )
        self.assertIn(
            "- `frontend`（负责：前端转存与上传链路 | 仓库：/workspace/webapp-frontend | 关键词：转存, 上传, 413 | 待拍板 1 / 在途 1）",
            be_msg,
        )
        # Sibling `state.md` private content MUST NOT leak into `backend` recovery anchor
        self.assertNotIn("SECRET_FRONTEND_DECISION_XYZ", be_msg)
        self.assertNotIn("SECRET_FRONTEND_TASK_999", be_msg)
        self.assertNotIn("SECRET_FRONTEND_KEY_DECISION", be_msg)
        # Registry cache was refreshed with 0600 permissions
        reg_path = self.home / "registry.json"
        self.assertTrue(reg_path.is_file())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(reg_path.stat().st_mode), 0o600)

        # 4. Compact recovery on `backend` refreshes registry and still includes L2 sibling directory
        _append_jsonl(self.transcript_be, {"step_index": 10, "type": "CHECKPOINT", "status": "DONE"})
        res_cp = self.hook.handle_pre_invocation(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-be-new",
                "artifactDirectoryPath": str(self.art_be),
                "transcriptPath": str(self.transcript_be),
                "lastUserInput": "继续",
                "cwd": "/workspace/api-server",
            },
            home=self.home,
        )
        cp_msg = res_cp["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("触发=compact", cp_msg)
        self.assertIn("其他大管家名录", cp_msg)
        self.assertIn("`frontend`（负责：前端转存与上传链路", cp_msg)
        self.assertNotIn("SECRET_FRONTEND_DECISION_XYZ", cp_msg)

    def test_registry_refresh_failure_is_fail_open(self) -> None:
        _append_jsonl(self.transcript_be, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead backend"})
        with mock.patch.object(self.hook, "load_or_rebuild_registry", side_effect=OSError("disk full")):
            res = self.hook.handle_pre_invocation(
                {
                    "hookEventName": "PreInvocation",
                    "invocationNum": 0,
                    "conversationId": "conv-failopen",
                    "artifactDirectoryPath": str(self.art_be),
                    "transcriptPath": str(self.transcript_be),
                    "lastUserInput": "/dev-lead backend",
                    "cwd": "/workspace/api-server",
                },
                home=self.home,
            )
        self.assertEqual(len(res.get("injectSteps", [])), 1)
        self.assertIn("实例=backend", res["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_meta_lead_creation_global_directory_and_dispatch_inbox_consumption(self) -> None:
        # Mark frontend with an alert (ready summary on disk) and claude harness metadata
        fe_reports = self.home / "frontend" / "reports"
        fe_reports.mkdir(parents=True, exist_ok=True)
        (fe_reports / "T9-1.summary.md").write_text("结论：已定位 413\n", encoding="utf-8")
        (self.home / "frontend" / ".owner.json").write_text(
            json.dumps({"conversationId": "conv-fe-0001", "harness": "claude"}),
            encoding="utf-8",
        )

        # 1. Create Meta-Lead via `/dev-lead --role meta director`
        art_meta = self.root / "brain-meta"
        tr_meta = art_meta / ".system_generated" / "logs" / "transcript.jsonl"
        _append_jsonl(tr_meta, {"step_index": 0, "type": "USER_INPUT", "content": "/dev-lead --role meta director"})
        res_meta = self.hook.handle_pre_invocation(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-meta-1",
                "artifactDirectoryPath": str(art_meta),
                "transcriptPath": str(tr_meta),
                "lastUserInput": "/dev-lead --role meta director",
                "cwd": "/workspace",
            },
            home=self.home,
        )
        meta_state = (self.home / "director" / "state.md").read_text(encoding="utf-8")
        self.assertIn("角色：meta", meta_state)
        self.assertIn("负责范围：全局总管（按注册表路由跨端大需求、监控各领域大管家健康度并统一收口）", meta_state)

        meta_msg = res_meta["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[总管全局名录（L1 渐进式注册表）]", meta_msg)
        self.assertIn("`frontend`", meta_msg)
        self.assertIn("前端转存与上传链路", meta_msg)
        self.assertIn("仓库：/workspace/webapp-frontend", meta_msg)
        self.assertIn("harness：claude", meta_msg)
        self.assertIn("待拍板 1 / 在途 1 / 告警 1", meta_msg)
        self.assertIn("`backend`", meta_msg)
        self.assertIn("严禁通读各领域大管家的 `state.md` 全文", meta_msg)
        self.assertIn("registry.py dispatch --to <lead>", meta_msg)
        # Must NOT leak subordinate domain leads' private state.md body details
        self.assertNotIn("SECRET_FRONTEND_DECISION_XYZ", meta_msg)
        self.assertNotIn("SECRET_FRONTEND_TASK_999", meta_msg)
        self.assertNotIn("SECRET_FRONTEND_KEY_DECISION", meta_msg)
        self.assertNotIn("SECRET_BACKEND_DECISION_ABC", meta_msg)

        # Compact recovery on hand-edited `角色：meta` keeps Meta-Lead mode
        _append_jsonl(tr_meta, {"step_index": 8, "type": "CHECKPOINT", "status": "DONE"})
        res_meta_cp = self.hook.handle_pre_invocation(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-meta-1",
                "artifactDirectoryPath": str(art_meta),
                "transcriptPath": str(tr_meta),
                "lastUserInput": "继续",
                "cwd": "/workspace",
            },
            home=self.home,
        )
        self.assertIn(
            "[总管全局名录（L1 渐进式注册表）]",
            res_meta_cp["injectSteps"][0]["systemMessage"]["systemMessage"],
        )

        # 2. CLI `list --json` and `route` commands
        env = dict(os.environ)
        env["DEV_LEAD_HOME"] = str(self.home)

        proc_list = subprocess.run(
            [sys.executable, str(REGISTRY_PATH), "list", "--json"],
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        listed = json.loads(proc_list.stdout)
        listed_by_name = {entry["name"]: entry for entry in listed["leads"]}
        self.assertEqual(listed_by_name["director"]["role"], "meta")
        self.assertEqual(listed_by_name["frontend"]["alert_count"], 1)

        proc_route = subprocess.run(
            [sys.executable, str(REGISTRY_PATH), "route", "--query", "排查转存 413 报错", "--cwd", "/workspace/webapp-frontend/src", "--json"],
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        routed = json.loads(proc_route.stdout)
        self.assertEqual(routed[0]["name"], "frontend")
        self.assertIn("repo", routed[0]["matched_reasons"])

        # 3. CLI `dispatch` delivers `[总管派单]` into frontend/inbox.jsonl (0600) + frontend/events.jsonl (0600)
        proc_dispatch = subprocess.run(
            [
                sys.executable,
                str(REGISTRY_PATH),
                "dispatch",
                "--to",
                "frontend",
                "--message",
                "[总管派单] 修复大文件转存 413 报错并补回归测试",
                "--from",
                "director",
                "--task",
                "M1-1",
                "--depends-on",
                "M0-1",
            ],
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        receipt = json.loads(proc_dispatch.stdout)
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["source"], "meta_dispatch")
        self.assertEqual(receipt["sender"], "director")
        self.assertEqual(receipt["target"], "frontend")
        self.assertEqual(receipt["taskId"], "M1-1")
        self.assertEqual(receipt["dependsOn"], ["M0-1"])

        inbox_path = self.home / "frontend" / "inbox.jsonl"
        events_path = self.home / "frontend" / "events.jsonl"
        self.assertTrue(inbox_path.is_file())
        self.assertTrue(events_path.is_file())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(inbox_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(events_path.stat().st_mode), 0o600)

        event_lines = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(event_lines), 1)
        self.assertEqual(event_lines[0]["type"], "meta_dispatched")
        self.assertEqual(event_lines[0]["sender"], "director")
        self.assertEqual(event_lines[0]["lead"], "frontend")
        self.assertEqual(event_lines[0]["taskId"], "M1-1")

        # Dispatching to nonexistent or traversal target fails cleanly with non-zero exit
        proc_bad = subprocess.run(
            [sys.executable, str(REGISTRY_PATH), "dispatch", "--to", "nonexistent-lead", "--message", "hi"],
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertNotEqual(proc_bad.returncode, 0)
        with self.assertRaises(ValueError):
            reg.dispatch_to_lead(self.home, target_lead="../escape", message="bad")
        with self.assertRaises(FileNotFoundError):
            reg.dispatch_to_lead(self.home, target_lead="missing-lead", message="hi")
        with self.assertRaises(ValueError):
            reg.dispatch_to_lead(self.home, target_lead="frontend", message="   ")

        # 4. Simulate `frontend` Hook wakeup consuming inbox.jsonl accurately and idempotently
        art_fe = self.root / "brain-fe"
        tr_fe = art_fe / ".system_generated" / "logs" / "transcript.jsonl"
        (art_fe / "scratch").mkdir(parents=True, exist_ok=True)
        (art_fe / "scratch" / ".dev-lead").write_text("frontend\n", encoding="utf-8")
        (art_fe / "scratch" / ".dev-lead-hook.json").write_text(
            json.dumps(
                {
                    "initialized_lead": "frontend",
                    "renamed_lead": "frontend",
                    "last_checkpoint_step": -1,
                    "last_prefs_hash": self.hook.hash_file(self.home / "preferences.md"),
                    "notified_ready_summaries": [],
                }
            ),
            encoding="utf-8",
        )
        _append_jsonl(tr_fe, {"step_index": 2, "type": "USER_INPUT", "content": "看下新消息"})
        res_fe_wake = self.hook.handle_pre_invocation(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-fe-0001",
                "artifactDirectoryPath": str(art_fe),
                "transcriptPath": str(tr_fe),
                "lastUserInput": "看下新消息",
                "cwd": "/workspace/webapp-frontend",
            },
            home=self.home,
        )
        injected_texts = [
            step["systemMessage"]["systemMessage"]
            for step in res_fe_wake.get("injectSteps", [])
        ]
        joined_wake = "\n".join(injected_texts)
        self.assertIn("[dev-lead 总管派单]", joined_wake)
        self.assertIn("[总管派单] 修复大文件转存 413 报错并补回归测试", joined_wake)
        self.assertIn("from=director", joined_wake)
        self.assertIn("task=M1-1", joined_wake)
        self.assertIn("depends=M0-1", joined_wake)
        # inbox.jsonl was atomically drained while events.jsonl audit log remains intact
        self.assertEqual(inbox_path.read_text(encoding="utf-8"), "")
        self.assertEqual(len(events_path.read_text(encoding="utf-8").splitlines()), 1)

        # Next normal turn on `frontend` is quiet (no duplicate delivery)
        _append_jsonl(tr_fe, {"step_index": 5, "type": "USER_INPUT", "content": "收到"})
        res_fe_next = self.hook.handle_pre_invocation(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-fe-0001",
                "artifactDirectoryPath": str(art_fe),
                "transcriptPath": str(tr_fe),
                "lastUserInput": "收到",
                "cwd": "/workspace/webapp-frontend",
            },
            home=self.home,
        )
        self.assertEqual(res_fe_next, {})


if __name__ == "__main__":
    unittest.main()
