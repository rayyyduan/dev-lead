#!/usr/bin/env python3
"""Regression tests for T32: preventing silent truncation of `instance.rules_md` during recovery/compact.

Covers:
  1. `core.context_builder.build_recovery_context` (budget=400, 2500, 4000 & CLI):
     L4 `instance.rules_md` is prioritized ahead of L1 `preferences.md` and survives long preferences.
  2. `hooks.messages.build_recovery_message` on oversized `state.md` (with `## 专属角色与规则` on disk):
     switches to budget summary mode yet still injects full standalone `instance.rules_md` before `preferences.md`.
  3. `hooks.messages.build_recovery_message` on small `state.md` (full projection mode):
     does not duplicate `instance.rules_md` when already completely contained in injected `state.md`;
     still injects when `state.md` on disk is stale/partial.
  4. Empty `instance.rules_md`: produces no empty standalone block or empty L4 rule lines.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_PATH = REPO_ROOT / "core" / "cli.py"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import core  # noqa: E402
import runtime  # noqa: E402
from core.context_builder import _fit_lines_with_notice, build_recovery_context, estimate_tokens  # noqa: E402
from hooks import messages as hm  # noqa: E402
from plugins.harnesses import get_plugin  # noqa: E402


def _make_long_preferences() -> str:
    lines = ["# 全局偏好与红线", "> 跨项目通用偏好"]
    for i in range(1, 35):
        lines.append(
            f"- 全局偏好规则 #{i:02d}：汇报使用简洁中文结论、保持输出结构稳定并遵守常规工程协作规范（长文本填充项 {i}）"
        )
    return "\n".join(lines) + "\n"


def _seed_large_instance(
    conn,
    home: Path,
    lead_name: str,
    *,
    rules_md: str,
    repo_dir: Path,
    task_count: int = 30,
) -> None:
    core.upsert_instance(
        conn,
        home,
        lead_name,
        scope="复杂多仓发布与回归治理",
        workspace=str(repo_dir),
        key_decisions=[f"架构决策 #{i}：严格保留实例专属约束并确保恢复链零静默截断" for i in range(1, 15)],
        rules_md=rules_md,
    )
    for i in range(1, task_count + 1):
        core.create_task(
            conn,
            home,
            lead_name,
            f"处理恢复链路与预算裁剪边界任务 #{i:02d} 并补齐回归测试验证",
            code=f"T{i}",
            agent_id=f"agent-{i}",
            sublines=[f"下一步：核验任务 {i} 的预算摘要与规则注入完整性"],
        )


class TestRulesTruncationPrevention(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.home = self.root / "dev-lead-home"
        self.repo = self.root / "demo-repo"
        self.home.mkdir(parents=True, exist_ok=True)
        self.repo.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_event(self, lead_name: str, harness: str = "antigravity"):
        plugin = get_plugin(harness)
        ev = plugin.parse_event({
            "hookEventName": "PreInvocation",
            "conversationId": f"sess-{lead_name}",
            "lastUserInput": f"/dev-lead {lead_name}",
            "cwd": str(self.repo),
        })
        return plugin, ev

    def test_01_context_builder_prioritizes_instance_rules_under_400_and_4000_budgets(self) -> None:
        (self.home / "preferences.md").write_text(_make_long_preferences(), encoding="utf-8")
        (self.home / "local.md").write_text("# Local\n- LOCAL_RULE_ALPHA: 本机规则仅限本地环境\n", encoding="utf-8")
        (self.repo / ".dev-lead.md").write_text("# Repo\n- REPO_RULE_BETA: 仓库规则必须跑单测\n", encoding="utf-8")
        inst_rules = (
            "## 专属纪律\n"
            "- INST_RULE_ONE: 发布前必须先核对灰度清单并输出回滚命令\n"
            "- INST_RULE_TWO: 仅允许修改白名单模块且严禁静默吞错\n"
            "- INST_RULE_THREE: 任何跨仓变更必须先汇报风险再执行"
        )
        conn = core.open_db(self.home)
        try:
            _seed_large_instance(conn, self.home, "budget-lead", rules_md=inst_rules, repo_dir=self.repo)

            # Tight budget (--budget 400): L4 instance rules survive and are never squeezed out by long preferences.md.
            pkg_400 = build_recovery_context(conn, self.home, lead_name="budget-lead", cwd=str(self.repo), token_budget=400)
            self.assertTrue(pkg_400["ok"])
            self.assertLessEqual(pkg_400["estimatedTokens"], 400)
            self.assertEqual(pkg_400["estimatedTokens"], estimate_tokens(pkg_400["text"]))
            rules_400 = pkg_400["sections"]["rules"]["text"]
            self.assertIn("[L4 实例专属]", rules_400)
            self.assertIn("INST_RULE_ONE", rules_400)
            self.assertIn("INST_RULE_TWO", rules_400)
            self.assertIn("INST_RULE_THREE", rules_400)
            if "[L1 全局]" in rules_400:
                self.assertLess(rules_400.index("[L4 实例专属]"), rules_400.index("[L1 全局]"))

            # Large budget (--budget 4000): L4 appears strictly before L3/L2/L1, and budget ceiling is respected.
            pkg_4000 = build_recovery_context(conn, self.home, lead_name="budget-lead", cwd=str(self.repo), token_budget=4000)
            self.assertTrue(pkg_4000["ok"])
            self.assertLessEqual(pkg_4000["estimatedTokens"], 4000)
            rules_4000 = pkg_4000["sections"]["rules"]["text"]
            self.assertIn("INST_RULE_ONE", rules_4000)
            self.assertIn("INST_RULE_THREE", rules_4000)
            self.assertIn("REPO_RULE_BETA", rules_4000)
            self.assertIn("LOCAL_RULE_ALPHA", rules_4000)
            self.assertIn("[L1 全局]", rules_4000)
            self.assertLess(rules_4000.index("[L4 实例专属]"), rules_4000.index("[L3 仓库共享]"))
            self.assertLess(rules_4000.index("[L3 仓库共享]"), rules_4000.index("[L2 本机]"))
            self.assertLess(rules_4000.index("[L2 本机]"), rules_4000.index("[L1 全局]"))

            # CLI smoke check for both --budget 400 and --budget 4000.
            for b in ("400", "4000"):
                proc = subprocess.run(
                    [sys.executable, str(CLI_PATH), "--home", str(self.home), "context", "build", "--lead", "budget-lead", "--budget", b],
                    capture_output=True, text=True, check=True,
                )
                cli_pkg = json.loads(proc.stdout)
                self.assertLessEqual(cli_pkg["estimatedTokens"], int(b))
                self.assertIn("INST_RULE_ONE", cli_pkg["sections"]["rules"]["text"])
        finally:
            conn.close()

    def test_02_hook_budget_summary_mode_injects_full_instance_rules_ahead_of_global_prefs(self) -> None:
        (self.home / "preferences.md").write_text(_make_long_preferences(), encoding="utf-8")
        (self.home / "local.md").write_text("# Local\n- LOCAL_ONLY_GUARD: 仅本机生效规则\n", encoding="utf-8")
        long_rule_tail = "TAIL_VERBATIM_CHECK_" + ("细节约束说明" * 26)
        inst_rules = (
            "## 实例铁律\n"
            "- INST_MUST_KEEP_A: 每次回复必须给出明确风险等级与下一步命令\n"
            f"- INST_MUST_KEEP_B: {long_rule_tail}"
        )
        conn = core.open_db(self.home)
        try:
            _seed_large_instance(conn, self.home, "large-lead", rules_md=inst_rules, repo_dir=self.repo)
            state_disk = (self.home / "large-lead" / "state.md").read_text(encoding="utf-8")
            # Precondition: on-disk `state.md` DOES contain `## 专属角色与规则` (the exact bug trigger).
            self.assertIn("## 专属角色与规则", state_disk)
            self.assertIn(long_rule_tail, state_disk)

            plugin, ev = self._make_event("large-lead")
            prefs_path, prefs_text, _ = hm.ensure_prefs(self.home)
            health = runtime.evaluate_instance_health(conn, self.home, "large-lead", emit_stalled_events=False)

            msg = hm.build_recovery_message(
                conn, self.home, plugin, ev, "large-lead",
                reason="compact", created=False, health=health, needs_rename=False,
                prefs_path=prefs_path, prefs_text=prefs_text, recovery_rules=["2. rule"],
            )
            # Switched to budget summary mode (full `state.md` was NOT injected).
            self.assertIn("当前实例预算摘要", msg)
            self.assertNotIn("当前实例只读投影", msg)

            # Standalone full `instance.rules_md` block MUST be injected intact with priority marker.
            self.assertIn("当前实例专属角色与规则 (instance.rules_md · 最高优先级，高于全局规则)", msg)
            self.assertIn("## 实例铁律", msg)
            self.assertIn("INST_MUST_KEEP_A", msg)
            self.assertIn(long_rule_tail, msg)

            # Ordering check: `instance.rules_md` comes BEFORE `preferences.md`, `local.md`, and budget summary.
            idx_inst = msg.index("当前实例专属角色与规则")
            idx_prefs = msg.index("全局偏好与红线 (preferences.md)")
            idx_local = msg.index("本机规则与受保护设备 (local.md")
            idx_summary = msg.index("当前实例预算摘要")
            self.assertLess(idx_inst, idx_prefs)
            self.assertLess(idx_prefs, idx_local)
            self.assertLess(idx_local, idx_summary)

            # Also verify under a very tight DEV_LEAD_CONTEXT_BUDGET env override.
            with mock.patch.dict(os.environ, {"DEV_LEAD_CONTEXT_BUDGET": "600"}, clear=False):
                msg_tight = hm.build_recovery_message(
                    conn, self.home, plugin, ev, "large-lead",
                    reason="compact", created=False, health=health, needs_rename=False,
                    prefs_path=prefs_path, prefs_text=prefs_text, recovery_rules=["2. rule"],
                )
            self.assertIn("当前实例预算摘要", msg_tight)
            self.assertIn(long_rule_tail, msg_tight)
            self.assertLess(msg_tight.index("当前实例专属角色与规则"), msg_tight.index("全局偏好与红线"))
        finally:
            conn.close()

    def test_03_hook_small_state_full_injection_avoids_duplicate_and_recovers_stale_state(self) -> None:
        (self.home / "preferences.md").write_text("# Global\n- 回复风格：cat-plain\n", encoding="utf-8")
        inst_rules = "UNIQUE_SMALL_STATE_RULE: 只汇报高优先级阻断项"
        conn = core.open_db(self.home)
        try:
            core.upsert_instance(conn, self.home, "small-lead", scope="轻量巡检", rules_md=inst_rules)
            plugin, ev = self._make_event("small-lead", harness="claude")
            prefs_path, prefs_text, _ = hm.ensure_prefs(self.home)
            health = runtime.evaluate_instance_health(conn, self.home, "small-lead", emit_stalled_events=False)

            # Small state.md contains complete `instance.rules_md` -> full projection mode, zero duplication.
            msg = hm.build_recovery_message(
                conn, self.home, plugin, ev, "small-lead",
                reason="compact", created=False, health=health, needs_rename=False,
                prefs_path=prefs_path, prefs_text=prefs_text, recovery_rules=["2. rule"],
            )
            self.assertIn("当前实例只读投影", msg)
            self.assertNotIn("当前实例预算摘要", msg)
            self.assertNotIn("当前实例专属角色与规则 (instance.rules_md", msg)
            self.assertEqual(msg.count("UNIQUE_SMALL_STATE_RULE"), 1)

            # Stale `state.md` on disk has header `## 专属角色与规则` but outdated content -> Hook injects fresh rules.
            state_path = self.home / "small-lead" / "state.md"
            stale_txt = state_path.read_text(encoding="utf-8").replace(inst_rules, "STALE_OUTDATED_RULE_ONLY")
            state_path.write_text(stale_txt, encoding="utf-8")
            msg_stale = hm.build_recovery_message(
                conn, self.home, plugin, ev, "small-lead",
                reason="compact", created=False, health=health, needs_rename=False,
                prefs_path=prefs_path, prefs_text=prefs_text, recovery_rules=["2. rule"],
            )
            self.assertIn("当前实例专属角色与规则 (instance.rules_md · 最高优先级，高于全局规则)", msg_stale)
            self.assertIn("UNIQUE_SMALL_STATE_RULE", msg_stale)
        finally:
            conn.close()

    def test_04_empty_instance_rules_produces_no_empty_blocks(self) -> None:
        (self.home / "preferences.md").write_text(_make_long_preferences(), encoding="utf-8")
        conn = core.open_db(self.home)
        try:
            # Small instance with empty `rules_md`.
            core.upsert_instance(conn, self.home, "empty-small", scope="无专属规则小实例", rules_md="")
            # Large instance with empty `rules_md` (triggers budget summary mode).
            _seed_large_instance(conn, self.home, "empty-large", rules_md="", repo_dir=self.repo)

            prefs_path, prefs_text, _ = hm.ensure_prefs(self.home)
            for lead, expect_summary in (("empty-small", False), ("empty-large", True)):
                plugin, ev = self._make_event(lead)
                health = runtime.evaluate_instance_health(conn, self.home, lead, emit_stalled_events=False)
                msg = hm.build_recovery_message(
                    conn, self.home, plugin, ev, lead,
                    reason="compact", created=False, health=health, needs_rename=False,
                    prefs_path=prefs_path, prefs_text=prefs_text, recovery_rules=["2. rule"],
                )
                self.assertNotIn("当前实例专属角色与规则", msg)
                self.assertNotIn("[L4 实例专属]", msg)
                if expect_summary:
                    self.assertIn("当前实例预算摘要", msg)
                else:
                    self.assertIn("当前实例只读投影", msg)

            pkg = build_recovery_context(conn, self.home, lead_name="empty-large", token_budget=400)
            self.assertTrue(pkg["ok"])
            self.assertLessEqual(pkg["estimatedTokens"], 400)
            self.assertNotIn("[L4 实例专属]", pkg["text"])

            # Whitespace-only `rules_md` behaves identically to empty string.
            core.upsert_instance(conn, self.home, "ws-lead", scope="纯空白规则实例", rules_md="   \n\t \n  ")
            plugin_ws, ev_ws = self._make_event("ws-lead")
            health_ws = runtime.evaluate_instance_health(conn, self.home, "ws-lead", emit_stalled_events=False)
            msg_ws = hm.build_recovery_message(
                conn, self.home, plugin_ws, ev_ws, "ws-lead",
                reason="compact", created=False, health=health_ws, needs_rename=False,
                prefs_path=prefs_path, prefs_text=prefs_text, recovery_rules=["2. rule"],
            )
            self.assertNotIn("当前实例专属角色与规则", msg_ws)
            self.assertNotIn("[L4 实例专属]", msg_ws)
        finally:
            conn.close()

    def test_05_p2_1_section_anchored_check_prevents_false_positive_and_handles_complex_formatting(self) -> None:
        (self.home / "preferences.md").write_text("# Global\n- 回复风格：cat-plain\n", encoding="utf-8")
        conn = core.open_db(self.home)
        try:
            # Case A: stale `state.md` has OLD rule under `## 专属角色与规则`, while an active task title mentions
            # the new rule text -> Hook MUST NOT false-positive skip standalone `instance.rules_md`.
            core.upsert_instance(conn, self.home, "fp-lead", scope="防假阳性", rules_md="MUST_USE_STRICT_MODE")
            core.create_task(conn, self.home, "fp-lead", "落实新规：MUST_USE_STRICT_MODE 与 ## 专属角色与规则 验收", code="T1")
            state_path = self.home / "fp-lead" / "state.md"
            stale_txt = state_path.read_text(encoding="utf-8").replace(
                "## 专属角色与规则\nMUST_USE_STRICT_MODE",
                "## 专属角色与规则\nOLD_STALE_RULE",
            )
            state_path.write_text(stale_txt, encoding="utf-8")

            plugin, ev = self._make_event("fp-lead", harness="claude")
            prefs_path, prefs_text, _ = hm.ensure_prefs(self.home)
            health = runtime.evaluate_instance_health(conn, self.home, "fp-lead", emit_stalled_events=False)
            msg_stale = hm.build_recovery_message(
                conn, self.home, plugin, ev, "fp-lead",
                reason="compact", created=False, health=health, needs_rename=False,
                prefs_path=prefs_path, prefs_text=prefs_text, recovery_rules=["2. rule"],
            )
            self.assertIn("当前实例专属角色与规则 (instance.rules_md · 最高优先级，高于全局规则)", msg_stale)

            # Case B: `state.md` has NO `## 专属角色与规则` section at all, only a task title containing that string.
            no_sec_txt = state_path.read_text(encoding="utf-8").split("\n## 专属角色与规则\n")[0] + "\n"
            state_path.write_text(no_sec_txt, encoding="utf-8")
            msg_no_sec = hm.build_recovery_message(
                conn, self.home, plugin, ev, "fp-lead",
                reason="compact", created=False, health=health, needs_rename=False,
                prefs_path=prefs_path, prefs_text=prefs_text, recovery_rules=["2. rule"],
            )
            self.assertIn("当前实例专属角色与规则 (instance.rules_md · 最高优先级，高于全局规则)", msg_no_sec)

            # Case C: complex multi-line rules (indented sub-bullets, blank lines, headings, KaTeX under cat-plain)
            # on a fresh small `state.md` -> zero duplication.
            complex_rules = (
                "## 审查细则\n"
                "- 主条目：$\\color{#c8b89d}{\\text{高优标记}}$\n"
                "  - 缩进子条目 COMPLEX_INDENT_MARKER\n\n"
                "> 严禁静默降级 BLOCKQUOTE_L4_MARKER"
            )
            core.upsert_instance(conn, self.home, "fmt-lead", scope="复杂格式", rules_md=complex_rules)
            plugin_fmt, ev_fmt = self._make_event("fmt-lead", harness="claude")
            health_fmt = runtime.evaluate_instance_health(conn, self.home, "fmt-lead", emit_stalled_events=False)
            msg_fmt = hm.build_recovery_message(
                conn, self.home, plugin_fmt, ev_fmt, "fmt-lead",
                reason="compact", created=False, health=health_fmt, needs_rename=False,
                prefs_path=prefs_path, prefs_text=prefs_text, recovery_rules=["2. rule"],
            )
            self.assertIn("当前实例只读投影", msg_fmt)
            self.assertNotIn("当前实例专属角色与规则 (instance.rules_md", msg_fmt)
            self.assertEqual(msg_fmt.count("COMPLEX_INDENT_MARKER"), 1)

            # Standalone `build_recovery_context` also preserves L4 blockquote rules.
            pkg_fmt = build_recovery_context(conn, self.home, lead_name="fmt-lead", token_budget=600)
            self.assertIn("BLOCKQUOTE_L4_MARKER", pkg_fmt["sections"]["rules"]["text"])
        finally:
            conn.close()

    def test_06_p2_2_and_p2_3_hook_summary_avoids_l4_starvation_and_fit_lines_omitted_count_exact(self) -> None:
        (self.home / "preferences.md").write_text(_make_long_preferences(), encoding="utf-8")
        long_inst_rules = "\n".join(
            f"- LONG_L4_RULE_{i:02d}: 必须严格执行第 {i} 号实例专属规范并留存验证记录" for i in range(1, 25)
        )
        conn = core.open_db(self.home)
        try:
            _seed_large_instance(conn, self.home, "starve-lead", rules_md=long_inst_rules, repo_dir=self.repo, task_count=24)
            plugin, ev = self._make_event("starve-lead")
            prefs_path, prefs_text, _ = hm.ensure_prefs(self.home)
            health = runtime.evaluate_instance_health(conn, self.home, "starve-lead", emit_stalled_events=False)

            msg = hm.build_recovery_message(
                conn, self.home, plugin, ev, "starve-lead",
                reason="compact", created=False, health=health, needs_rename=False,
                prefs_path=prefs_path, prefs_text=prefs_text, recovery_rules=["2. rule"],
            )
            self.assertIn("当前实例专属角色与规则 (instance.rules_md · 最高优先级，高于全局规则)", msg)
            self.assertIn("LONG_L4_RULE_24", msg)
            summary_part = msg.split("当前实例预算摘要", 1)[1]
            # Summary does not duplicate L4 rules and keeps identity & active tasks alive.
            self.assertNotIn("[L4 实例专属]", summary_part)
            self.assertIn("实例：`starve-lead`", summary_part)
            self.assertIn("`T1`", summary_part)

            # Standalone `build_recovery_context` at budget=400 STILL keeps L4 first AND keeps identity non-empty.
            pkg_400 = build_recovery_context(conn, self.home, lead_name="starve-lead", token_budget=400)
            self.assertLessEqual(pkg_400["estimatedTokens"], 400)
            self.assertIn("[L4 实例专属]", pkg_400["sections"]["rules"]["text"])
            self.assertIn("starve-lead", pkg_400["sections"]["identity"]["text"])
        finally:
            conn.close()

        # P2-3: when `_fit_lines_with_notice` drops all items on overflow fallback, notice count equals `omitted == total`.
        items = [f"- 条目 {i}：" + ("长内容填充" * 12) for i in range(1, 4)]
        rendered, omitted = _fit_lines_with_notice("## 1. 身份约定", items, 22, "- …（省略了 {n} 条）")
        self.assertEqual(omitted, 3)
        self.assertIn("省略了 3 条", rendered)
        self.assertLessEqual(estimate_tokens(rendered), 22)


if __name__ == "__main__":
    unittest.main()
