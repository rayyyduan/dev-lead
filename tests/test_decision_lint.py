"""Comprehensive unit tests for `core/decision_lint.py` (6 hard rules + 2 soft warnings + allow_freeform)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import (  # noqa: E402
    KernelError,
    lint_decision,
    normalize_decision_title,
    open_db,
    open_decision,
    upsert_instance,
)
from core.errors import ERROR_INVALID_ARGS  # noqa: E402
from runtime.mcp_server import DevLeadMCPServer  # noqa: E402


VALID_BODY = "当前接口超时率上升到 3.2%，需要确认默认重试策略与降级方案。"
VALID_OPTIONS = [
    {"key": "A", "label": "启用指数退避重试", "recommended": True, "detail": "最多重试 2 次"},
    {"key": "B", "label": "保持失败直返", "recommended": False, "detail": "由调用方自行决定"},
]


class TestDecisionLint(unittest.TestCase):
    def test_valid_decision_passes_with_zero_warnings(self) -> None:
        warnings = lint_decision("接口超时是否开启自动重试", VALID_BODY, VALID_OPTIONS)
        self.assertEqual(warnings, [])

    def test_hard_rule_1_title_length_4_to_80_non_ws(self) -> None:
        # Too short (3 non-ws chars, even with spaces)
        for bad_title in ("", "   ", "选 A", "abc", "  a  b  c  "):
            with self.assertRaises(KernelError) as ctx:
                lint_decision(bad_title, VALID_BODY, VALID_OPTIONS)
            self.assertEqual(ctx.exception.error_code, ERROR_INVALID_ARGS)
            self.assertEqual(ctx.exception.details.get("rule"), "title_length")

        # Exactly 4 non-ws chars passes
        self.assertEqual(lint_decision("启用缓存", VALID_BODY, VALID_OPTIONS), [])

        # Exactly 80 non-ws chars passes
        self.assertEqual(lint_decision("测" * 80, VALID_BODY, VALID_OPTIONS), [])

        # 81 non-ws chars fails
        with self.assertRaises(KernelError) as ctx_long:
            lint_decision("测" * 81, VALID_BODY, VALID_OPTIONS)
        self.assertEqual(ctx_long.exception.error_code, ERROR_INVALID_ARGS)
        self.assertEqual(ctx_long.exception.details.get("rule"), "title_length")

    def test_hard_rule_2_options_count_and_allow_freeform_exemption(self) -> None:
        # 0, 1, 5 options rejected by default
        for count in (0, 1, 5):
            opts = [
                {"key": chr(ord("A") + i), "label": f"具体方案{i + 1}", "recommended": (i == 0)}
                for i in range(count)
            ]
            with self.assertRaises(KernelError) as ctx:
                lint_decision("选择构建缓存策略", VALID_BODY, opts)
            self.assertEqual(ctx.exception.error_code, ERROR_INVALID_ARGS)
            self.assertEqual(ctx.exception.details.get("rule"), "options_count")

        # 2, 3, 4 options accepted
        for count in (2, 3, 4):
            opts = [
                {"key": chr(ord("A") + i), "label": f"具体方案{i + 1}", "recommended": (i == 0)}
                for i in range(count)
            ]
            self.assertEqual(lint_decision("选择构建缓存策略", VALID_BODY, opts), [])

        # allow_freeform=True exempts option count check (0 or 1 option allowed)
        self.assertEqual(lint_decision("请补充自定义发布窗口时间", VALID_BODY, [], allow_freeform=True), [])
        self.assertEqual(
            lint_decision("请补充自定义发布窗口时间", VALID_BODY, [VALID_OPTIONS[0]], allow_freeform=True),
            [],
        )

    def test_hard_rule_3_non_empty_and_unique_option_labels_and_keys(self) -> None:
        # Empty label
        with self.assertRaises(KernelError) as ctx_empty:
            lint_decision(
                "选择日志存储引擎", VALID_BODY,
                [{"key": "A", "label": "   "}, {"key": "B", "label": "本地 SQLite"}],
            )
        self.assertEqual(ctx_empty.exception.error_code, ERROR_INVALID_ARGS)
        self.assertEqual(ctx_empty.exception.details.get("rule"), "option_empty_label")

        # Duplicate normalized label (whitespace + case insensitive)
        with self.assertRaises(KernelError) as ctx_dup_lbl:
            lint_decision(
                "选择日志存储引擎", VALID_BODY,
                [{"key": "A", "label": "Use  SQLite"}, {"key": "B", "label": "use sqlite"}],
            )
        self.assertEqual(ctx_dup_lbl.exception.error_code, ERROR_INVALID_ARGS)
        self.assertEqual(ctx_dup_lbl.exception.details.get("rule"), "duplicate_option_label")

        # Duplicate normalized key
        with self.assertRaises(KernelError) as ctx_dup_key:
            lint_decision(
                "选择日志存储引擎", VALID_BODY,
                [{"key": "A", "label": "使用本地 SQLite"}, {"key": "a", "label": "使用远端存储"}],
            )
        self.assertEqual(ctx_dup_key.exception.error_code, ERROR_INVALID_ARGS)
        self.assertEqual(ctx_dup_key.exception.details.get("rule"), "duplicate_option_key")

    def test_hard_rule_4_placeholder_ban_on_title_and_options(self) -> None:
        for ph_title in ("TODO", "placeholder", "待定待定"[:2], "选项A1", "option 1", "......", "TBD: 1"):
            if len(ph_title.replace(" ", "")) < 4:
                continue
            with self.assertRaises(KernelError) as ctx:
                lint_decision(ph_title, VALID_BODY, VALID_OPTIONS)
            self.assertEqual(ctx.exception.error_code, ERROR_INVALID_ARGS, ph_title)
            self.assertEqual(ctx.exception.details.get("rule"), "placeholder_title", ph_title)

        for ph_opt in ("TBD", "TODO", "待定", "选项A", "选项 1", "option 1", "Option B", "...", "……", "placeholder"):
            with self.assertRaises(KernelError) as ctx:
                lint_decision(
                    "选择发布策略", VALID_BODY,
                    [{"key": "A", "label": "立即灰度发布", "recommended": True}, {"key": "B", "label": ph_opt}],
                )
            self.assertEqual(ctx.exception.error_code, ERROR_INVALID_ARGS, ph_opt)
            self.assertEqual(ctx.exception.details.get("rule"), "placeholder_option", ph_opt)

    def test_hard_rule_5_body_minimum_8_non_ws_chars(self) -> None:
        for short_body in ("", "   \n\t ", "短背景", "1234567", "  a b c d e f g  "):
            with self.assertRaises(KernelError) as ctx:
                lint_decision("是否切换新连接池", short_body, VALID_OPTIONS)
            self.assertEqual(ctx.exception.error_code, ERROR_INVALID_ARGS)
            self.assertEqual(ctx.exception.details.get("rule"), "body_too_short")

        self.assertEqual(lint_decision("是否切换新连接池", "一二三四五六七八", VALID_OPTIONS), [])

    def test_hard_rule_6_at_most_one_recommended_option(self) -> None:
        with self.assertRaises(KernelError) as ctx:
            lint_decision(
                "选择告警收敛策略", VALID_BODY,
                [
                    {"key": "A", "label": "按分钟聚合发送", "recommended": True},
                    {"key": "B", "label": "按严重级别过滤", "recommended": True},
                ],
            )
        self.assertEqual(ctx.exception.error_code, ERROR_INVALID_ARGS)
        self.assertEqual(ctx.exception.details.get("rule"), "multiple_recommended")

    def test_soft_warnings_jargon_long_body_no_recommended_and_max_two_cap(self) -> None:
        # 1) Bare hash / UUID / task ID / dec- prefix triggers soft warning (still allowed!)
        for jargon_title in (
            "是否回滚提交 9f8e7d6c5b4a3210",
            "确认任务 t-018c6b842f 方案",
            "同步决策 dec-ab12cd34ef56",
            "检查 550e8400-e29b-41d4-a716-446655440000 状态",
        ):
            warns = lint_decision(jargon_title, VALID_BODY, VALID_OPTIONS)
            self.assertEqual(len(warns), 1, jargon_title)
            self.assertIn("内部 ID", warns[0])

        # 2) Body > 400 chars triggers soft warning
        long_body = "背景说明。" * 90  # 450 chars
        warns_long = lint_decision("是否启用分页缓存", long_body, VALID_OPTIONS)
        self.assertEqual(len(warns_long), 1)
        self.assertIn("400", warns_long[0])

        # 3) 2-4 options with no recommended triggers soft warning
        no_rec_opts = [{"key": "A", "label": "立即切换"}, {"key": "B", "label": "下周再切"}]
        warns_no_rec = lint_decision("是否切换新调度器", VALID_BODY, no_rec_opts)
        self.assertEqual(len(warns_no_rec), 1)
        self.assertIn("recommended", warns_no_rec[0])

        # 4) Triggering all 3 soft rules is strictly capped at 2 warnings!
        warns_all = lint_decision("检查任务 t-018c6b842f 方案", long_body, no_rec_opts)
        self.assertEqual(len(warns_all), 2)

    def test_linter_guards_kernel_and_mcp_entrypoints(self) -> None:
        self.assertEqual(normalize_decision_title("  发布  方案 A  "), "发布 方案 a")
        with tempfile.TemporaryDirectory(prefix="dl-lint-") as td:
            home = Path(td)
            conn = open_db(home)
            try:
                upsert_instance(conn, home, "alpha", scope="core")
                with self.assertRaises(KernelError) as ctx:
                    open_decision(conn, home, "alpha", "是否开启新网关", body="", options=VALID_OPTIONS)
                self.assertEqual(ctx.exception.error_code, ERROR_INVALID_ARGS)
            finally:
                conn.close()

            srv = DevLeadMCPServer(home=home, prefer_uds=False)
            with self.assertRaises(KernelError) as mcp_ctx:
                srv.call_tool(
                    "devlead_decision_open",
                    {
                        "lead": "alpha",
                        "title": "是否开启新网关",
                        "body": VALID_BODY,
                        "options": [{"label": "选项A"}, {"label": "保留现有网关"}],
                    },
                )
            self.assertEqual(mcp_ctx.exception.error_code, ERROR_INVALID_ARGS)

            # Case-insensitive auto-key assignment: explicit lowercase 'a' must assign 'B' (never collide with 'A')
            ok_mcp = srv.call_tool(
                "devlead_decision_open",
                {
                    "lead": "alpha",
                    "title": "确认缓存落盘存储方式",
                    "body": VALID_BODY,
                    "options": [
                        {"key": "a", "label": "使用本地缓存", "recommended": True},
                        {"label": "使用远端缓存"},
                    ],
                },
            )
            self.assertTrue(ok_mcp["ok"])
            self.assertEqual([o["key"] for o in ok_mcp["decision"]["options"]], ["a", "B"])

            from runtime.cli_handlers import parse_decision_opts

            parsed_cli = parse_decision_opts(["a*: 使用本地缓存", "使用远端缓存"])
            self.assertEqual([o["key"] for o in parsed_cli], ["a", "B"])


if __name__ == "__main__":
    unittest.main()
