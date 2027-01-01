#!/usr/bin/env python3
"""Unit tests for T44: compact default CLI views + `--full` / `--all` across 4 read commands.

Covers:
1. `task list` (default active-only compact, `--all`, `--full`, `--status` priority, `--lead` vs cross-lead)
2. `decision list` (default compact, option label projection, `--full`, preserved `--status` behavior)
3. `comm chats` (default compact, optional fields omission, `--full`)
4. `comm history` (default compact, message projection, non-text/attachments/reply_to/mentioned, `--full`)
5. 100% parity between local CLI (`dispatch_cli_command`/`handle_comm_cli_entry`) and UDS `_op_cli`
6. Internal store APIs remain untouched and return full records
7. Representative byte-size reduction check
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.schema import open_db  # noqa: E402
from core.store import (  # noqa: E402
    complete_task,
    create_decision,
    create_task,
    list_decisions,
    list_tasks,
    resolve_decision,
    update_task,
    upsert_instance,
)
from runtime.cli import build_parser  # noqa: E402
from runtime.cli_handlers import dispatch_cli_command  # noqa: E402
from runtime.cli_views import compact_comm_history_message, compact_decision_option  # noqa: E402
from runtime.message_center.comm_shortcuts import handle_comm_cli_entry  # noqa: E402
from runtime.message_center.directory_store import list_chats, upsert_chat  # noqa: E402
from runtime.message_center.models import ActorContext, Channel  # noqa: E402
from runtime.message_center.rpc import MessageCenterSupervisor  # noqa: E402
from runtime.service import DevLeadServiceServer  # noqa: E402

ADMIN = ActorContext(actor_type="admin", authenticated=True)
CLI_SCRIPT = REPO_ROOT / "runtime" / "cli.py"


class TestCliCompactViews(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.parser = build_parser()
        self.conn = open_db(self.home)
        upsert_instance(self.conn, self.home, "alpha", role="lead", scope="Alpha")
        upsert_instance(self.conn, self.home, "beta", role="lead", scope="Beta")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _seed_tasks(self) -> dict[str, str]:
        t_act = create_task(
            self.conn, self.home, "alpha", "实现 CLI 精简视图",
            code="T44", agent_id="agent-44", model_tier="pro",
            summary_path="/tmp/t44.summary.md",
            depends_on=["T40", "T41"],
            sublines=["子线1：task list", "子线2：decision list", "子线3：comm"],
            raw_text="一大段原始任务正文" * 40,
            ext_ref="github:acme/repo#44",
        )
        t_done = create_task(
            self.conn, self.home, "alpha", "已完成旧任务",
            code="T43", agent_id="agent-43",
            depends_on=["T40"],
            sublines=["已完成子线"],
            raw_text="已完成任务的大段原始记录" * 40,
        )
        complete_task(self.conn, self.home, t_done["id"], force=True)
        t_cancel = create_task(
            self.conn, self.home, "alpha", "已取消实验任务",
            code="T42", raw_text="取消说明" * 20,
        )
        update_task(self.conn, self.home, t_cancel["id"], lifecycle_state="cancelled")
        t_beta = create_task(
            self.conn, self.home, "beta", "跨实例在途任务",
            code="B01", agent_id="agent-b1",
            raw_text="Beta 原始文本" * 30,
        )
        return {
            "active": t_act["id"],
            "done": t_done["id"],
            "cancelled": t_cancel["id"],
            "beta": t_beta["id"],
        }

    def _seed_decisions(self) -> None:
        create_decision(
            self.conn, self.home, "alpha", "四条 CLI 默认精简方案",
            decision_id="P1",
            body="这是一段很长的决策背景描述。" * 30,
            issue_id="44",
            issue_url="https://example.com/issues/44",
            options=[
                {"key": "A", "label": "独立 cli_views.py 投影", "recommended": True, "detail": "详细说明" * 20},
                {"key": "B", "label": "内联写法（推荐）", "recommended": False, "detail": "重复推荐文案不叠加"},
                {"label": "维持原状", "recommended": False},
            ],
            evidences=[{"kind": "benchmark", "note": "实测数据" * 20}],
        )
        create_decision(
            self.conn, self.home, "alpha", "已拍板历史决策",
            decision_id="P2",
            body="历史正文" * 20,
            options=[
                {"key": "A", "label": "执行", "recommended": True},
                {"key": "B", "label": "暂缓", "recommended": False},
            ],
        )
        resolve_decision(self.conn, self.home, "P2", lead_name="alpha", selected_option="A", note="ok")
        create_decision(
            self.conn, self.home, "beta", "Beta 待拍板项",
            decision_id="P1",
            body="Beta 决策正文" * 20,
            options=[],
            allow_freeform=True,
        )

    def _make_comm_port_handler(self, *, empty_cursor: bool = False):
        def _port_h(_ch: Channel, op: str, _payload: dict[str, Any]) -> dict[str, Any]:
            if op == "channel.describe":
                return {"ok": True, "result": {"portCapabilities": {"update": True, "get_messages": True}}}
            if op == "channel.get_messages":
                return {
                    "ok": True,
                    "result": {
                        "ok": True,
                        "messages": [
                            {
                                "message_id": "m1",
                                "chat_id": "wr_core_1",
                                "chat_type": "group",
                                "sender_id": "u_alice",
                                "sender_name": "爱丽丝",
                                "text": "收到，马上处理",
                                "timestamp_ms": 1700000001000,
                                "mentioned": False,
                                "reply_to": "",
                                "seq": 10,
                            },
                            {
                                "id": "m2",
                                "chat_id": "wr_core_1",
                                "chat_type": "group",
                                "sender_id": "u_bob",
                                "sender_name": "u_bob",
                                "content": {"type": "text", "text": "@管家 请看下状态"},
                                "timestamp_ms": 1700000002000,
                                "mentioned": True,
                                "reply_to": {"message_id": "m1", "sender_name": "爱丽丝", "empty": ""},
                            },
                            {
                                "message_id": "m3",
                                "chat_id": "wr_core_1",
                                "chat_type": "group",
                                "sender_id": "u_carol",
                                "sender_name": "卡罗尔",
                                "content": {
                                    "type": "image",
                                    "url": "https://cdn.example.com/a.png",
                                    "empty_field": None,
                                    "attachments": [
                                        {"type": "image", "name": "shot.png", "size": 2048, "raw": "HUGE_BLOB", "url": ""},
                                    ],
                                },
                                "timestamp_ms": 1700000003000,
                                "mentioned": False,
                            },
                        ],
                        "next_cursor": None if empty_cursor else "cur-next-1",
                        "is_end": empty_cursor,
                    },
                }
            return {"ok": True, "result": {}}

        return _port_h

    def test_task_list_default_all_full_status_and_lead_name(self) -> None:
        ids = self._seed_tasks()

        # Default with --lead: active only, compact fields, no lead_name
        res_lead = dispatch_cli_command(self.home, self.parser.parse_args(["task", "list", "--lead", "alpha"]))
        self.assertTrue(res_lead["ok"])
        self.assertEqual([t["id"] for t in res_lead["tasks"]], [ids["active"]])
        task_item = res_lead["tasks"][0]
        self.assertEqual(
            set(task_item.keys()),
            {"id", "code", "state", "version", "status", "lifecycle_state", "title", "agent_id", "verification_level", "summary_path", "updated_at_ms"},
        )
        self.assertEqual(task_item["state"], "working")
        self.assertEqual(task_item["version"], 1)
        self.assertEqual(task_item["code"], "T44")
        self.assertEqual(task_item["agent_id"], "agent-44")
        self.assertEqual(task_item["summary_path"], "/tmp/t44.summary.md")

        # Default without --lead: active across all leads, includes lead_name
        res_cross = dispatch_cli_command(self.home, self.parser.parse_args(["task", "list"]))
        self.assertEqual({t["id"] for t in res_cross["tasks"]}, {ids["active"], ids["beta"]})
        for t in res_cross["tasks"]:
            self.assertIn("lead_name", t)
            self.assertNotIn("raw_text", t)
            self.assertNotIn("depends_on", t)
            self.assertNotIn("sublines", t)

        # --all: all statuses, still compact
        res_all = dispatch_cli_command(self.home, self.parser.parse_args(["task", "list", "--lead", "alpha", "--all"]))
        self.assertEqual({t["id"] for t in res_all["tasks"]}, {ids["active"], ids["done"], ids["cancelled"]})
        for t in res_all["tasks"]:
            self.assertNotIn("raw_text", t)
            self.assertNotIn("sublines", t)

        # --full without --all: active only, full fields
        res_full = dispatch_cli_command(self.home, self.parser.parse_args(["task", "list", "--lead", "alpha", "--full"]))
        self.assertEqual([t["id"] for t in res_full["tasks"]], [ids["active"]])
        self.assertIn("raw_text", res_full["tasks"][0])
        self.assertEqual(res_full["tasks"][0]["depends_on"], ["T40", "T41"])
        self.assertEqual(len(res_full["tasks"][0]["sublines"]), 3)

        # --all --full: all statuses + full fields
        res_all_full = dispatch_cli_command(self.home, self.parser.parse_args(["task", "list", "--lead", "alpha", "--all", "--full"]))
        self.assertEqual(len(res_all_full["tasks"]), 3)
        self.assertIn("raw_text", res_all_full["tasks"][0])

        # Explicit --status overrides --all
        res_done = dispatch_cli_command(self.home, self.parser.parse_args(["task", "list", "--lead", "alpha", "--status", "done", "--all"]))
        self.assertEqual([t["id"] for t in res_done["tasks"]], [ids["done"]])
        self.assertNotIn("raw_text", res_done["tasks"][0])

        res_cancel_full = dispatch_cli_command(self.home, self.parser.parse_args(["task", "list", "--lead", "alpha", "--status", "cancelled", "--full"]))
        self.assertEqual([t["id"] for t in res_cancel_full["tasks"]], [ids["cancelled"]])
        self.assertIn("raw_text", res_cancel_full["tasks"][0])

        # Internal core.store.list_tasks remains completely untouched
        internal_all = list_tasks(self.conn, "alpha")
        self.assertEqual(len(internal_all), 3)
        self.assertIn("raw_text", internal_all[0])

    def test_decision_list_compact_options_full_and_status(self) -> None:
        self._seed_decisions()

        # Default with --lead: preserves existing status=None (all statuses for alpha), compact view, no lead_name
        res_lead = dispatch_cli_command(self.home, self.parser.parse_args(["decision", "list", "--lead", "alpha"]))
        self.assertTrue(res_lead["ok"])
        self.assertEqual([d["decision_id"] for d in res_lead["decisions"]], ["P1", "P2"])
        p1 = res_lead["decisions"][0]
        self.assertEqual(set(p1.keys()), {"decision_id", "title", "status", "version", "options", "updated_at_ms"})
        self.assertEqual(p1["version"], 1)
        self.assertEqual(
            p1["options"],
            [
                "A: 独立 cli_views.py 投影（推荐）",
                "B: 内联写法（推荐）",
                "维持原状",
            ],
        )

        # Cross-lead without --lead: includes lead_name
        res_cross = dispatch_cli_command(self.home, self.parser.parse_args(["decision", "list", "--status", "pending"]))
        self.assertEqual(len(res_cross["decisions"]), 2)
        for d in res_cross["decisions"]:
            self.assertIn("lead_name", d)
            self.assertNotIn("raw_markdown", d)
            self.assertNotIn("body", d)
            self.assertNotIn("body_lines", d)
            self.assertNotIn("evidences", d)

        # --full returns complete decision objects
        res_full = dispatch_cli_command(self.home, self.parser.parse_args(["decision", "list", "--lead", "alpha", "--status", "pending", "--full"]))
        self.assertEqual(len(res_full["decisions"]), 1)
        p1_full = res_full["decisions"][0]
        self.assertIn("raw_markdown", p1_full)
        self.assertIn("body_lines", p1_full)
        self.assertIn("evidences", p1_full)
        self.assertIsInstance(p1_full["options"][0], dict)
        self.assertIn("detail", p1_full["options"][0])

        # Option edge cases
        self.assertEqual(compact_decision_option(" 纯文本 "), "纯文本")
        self.assertEqual(compact_decision_option({}), "")
        self.assertEqual(compact_decision_option({"label": "Go (recommended)", "recommended": True}), "Go (recommended)")
        self.assertEqual(compact_decision_option({"key": "B", "label": "内联写法（推荐）", "recommended": True}), "B: 内联写法（推荐）")
        self.assertEqual(compact_decision_option({"key": "D", "label": "", "detail": "仅 detail 兜底"}), "D: 仅 detail 兜底")
        self.assertEqual(compact_decision_option({"key": "E"}), "E")

        # Internal list_decisions remains untouched
        internal_pending = list_decisions(self.conn, "alpha", status="pending")
        self.assertIn("raw_markdown", internal_pending[0])

    def test_comm_chats_and_history_compact_and_full(self) -> None:
        sup = MessageCenterSupervisor(self.home, enable_transports=False, enable_http_bridge=False, dispatch_on_write=False)
        sup.channel_deliverer.register_port_handler("ch-main", self._make_comm_port_handler(empty_cursor=False))
        sup.center.register_channel(ADMIN, channel_id="ch-main", plugin_id="plugin.mock", account_ref="bot-1", conn=self.conn)
        upsert_chat(self.conn, "ch-main", "wr_core_1", name="核心研发群", member_count=12, manual_label="主力群", manual_notes="重点关注")
        upsert_chat(self.conn, "ch-main", "u_dm_1", name="老板私聊", member_count=None, manual_label="", manual_notes="")

        # comm chats default compact
        chats_compact = handle_comm_cli_entry(self.home, self.parser.parse_args(["comm", "chats"]), supervisor=sup)
        self.assertTrue(chats_compact["ok"])
        self.assertEqual(chats_compact["count"], 2)
        by_name = {c["name"]: c for c in chats_compact["chats"]}
        grp = by_name["核心研发群"]
        dm = by_name["老板私聊"]
        self.assertEqual(set(grp.keys()), {"chat_id", "channel_id", "name", "member_count", "label", "notes"})
        self.assertEqual(grp["channel_id"], "ch-main")
        self.assertEqual(grp["member_count"], 12)
        self.assertEqual(grp["label"], "主力群")
        self.assertEqual(grp["notes"], "重点关注")
        self.assertEqual(set(dm.keys()), {"chat_id", "channel_id", "name"})

        # comm chats --full
        chats_full = handle_comm_cli_entry(self.home, self.parser.parse_args(["comm", "chats", "--full"]), supervisor=sup)
        self.assertEqual(chats_full["count"], 2)
        for c in chats_full["chats"]:
            for full_key in ("shortId", "displayId", "channelId", "chatId", "manualLabel", "manualNotes", "memberCount", "fetchedAtMs", "updatedAtMs"):
                self.assertIn(full_key, c)

        # Internal list_chats untouched
        self.assertEqual(len(list_chats(self.conn)), 2)

        # comm history default compact
        hist_compact = handle_comm_cli_entry(
            self.home, self.parser.parse_args(["comm", "history", "--chat-id", grp["chat_id"]]), supervisor=sup,
        )
        self.assertEqual(set(hist_compact.keys()), {"ok", "chat_id", "count", "messages", "next_cursor", "is_end"})
        self.assertEqual(hist_compact["count"], 3)
        self.assertEqual(hist_compact["next_cursor"], "cur-next-1")
        self.assertFalse(hist_compact["is_end"])

        m1, m2, m3 = hist_compact["messages"]
        self.assertEqual(set(m1.keys()), {"message_id", "sender_id", "sender_name", "text", "timestamp_ms"})
        self.assertEqual(m1["sender_name"], "爱丽丝")
        self.assertNotIn("mentioned", m1)
        self.assertNotIn("reply_to", m1)
        self.assertNotIn("chat_id", m1)
        self.assertNotIn("chat_type", m1)

        self.assertEqual(set(m2.keys()), {"message_id", "sender_id", "text", "timestamp_ms", "mentioned", "reply_to"})
        self.assertEqual(m2["message_id"], "m2")
        self.assertNotIn("sender_name", m2)  # omitted because sender_name == sender_id
        self.assertNotIn("content", m2)  # hoisted text from content={"type": "text", "text": ...}
        self.assertTrue(m2["mentioned"])
        self.assertEqual(m2["reply_to"], {"message_id": "m1", "sender_name": "爱丽丝"})

        self.assertEqual(m3["content"], {"type": "image", "url": "https://cdn.example.com/a.png"})
        self.assertEqual(m3["attachments"], [{"type": "image", "name": "shot.png", "size": 2048}])
        self.assertNotIn("text", m3)

        # comm history when next_cursor is empty -> next_cursor omitted
        sup.channel_deliverer.register_port_handler("ch-main", self._make_comm_port_handler(empty_cursor=True))
        hist_end = handle_comm_cli_entry(
            self.home, self.parser.parse_args(["comm", "history", "--chat-id", grp["chat_id"]]), supervisor=sup,
        )
        self.assertNotIn("next_cursor", hist_end)
        self.assertTrue(hist_end["is_end"])

        # comm history --full
        hist_full = handle_comm_cli_entry(
            self.home, self.parser.parse_args(["comm", "history", "--chat-id", grp["chat_id"], "--full"]), supervisor=sup,
        )
        for full_key in ("channelId", "chatId", "chatShortId", "nextCursor", "isEnd"):
            self.assertIn(full_key, hist_full)
        self.assertEqual(hist_full["messages"][0]["chat_type"], "group")

    def test_local_cli_and_uds_op_cli_100_percent_parity(self) -> None:
        self._seed_tasks()
        self._seed_decisions()
        srv = DevLeadServiceServer(self.home, enable_comm_transports=False, enable_wecom_http=False)
        try:
            srv.comm_supervisor.channel_deliverer.register_port_handler("ch-main", self._make_comm_port_handler())
            srv.comm_supervisor.center.register_channel(
                ADMIN, channel_id="ch-main", plugin_id="plugin.mock", account_ref="bot-1", conn=self.conn,
            )
            upsert_chat(self.conn, "ch-main", "wr_core_1", name="核心群", member_count=8, manual_label="研发")

            cases = [
                ["task", "list"],
                ["task", "list", "--lead", "alpha"],
                ["task", "list", "--lead", "alpha", "--all"],
                ["task", "list", "--lead", "alpha", "--full"],
                ["task", "list", "--lead", "alpha", "--all", "--full"],
                ["task", "list", "--lead", "alpha", "--status", "done"],
                ["decision", "list"],
                ["decision", "list", "--lead", "alpha"],
                ["decision", "list", "--lead", "alpha", "--status", "pending"],
                ["decision", "list", "--lead", "alpha", "--full"],
                ["comm", "chats"],
                ["comm", "chats", "--full"],
                ["comm", "history", "--chat-id", "group_1"],
                ["comm", "history", "--chat-id", "group_1", "--full"],
            ]
            for argv in cases:
                parsed = self.parser.parse_args(argv)
                if argv[0] == "comm":
                    local_res = handle_comm_cli_entry(self.home, parsed, supervisor=srv.comm_supervisor)
                else:
                    local_res = dispatch_cli_command(self.home, parsed)
                uds_resp = srv._op_cli({"op": "cli", "args": argv, "env": {}})
                self.assertTrue(uds_resp["ok"], (argv, uds_resp))
                self.assertEqual(uds_resp["result"], local_res, f"Mismatch for {argv}")
        finally:
            srv.cleanup()

    def test_subprocess_cli_smoke_and_byte_size_reduction(self) -> None:
        self._seed_tasks()
        self._seed_decisions()

        def _run(*args: str) -> tuple[int, dict[str, Any]]:
            proc = subprocess.run(
                [sys.executable, str(CLI_SCRIPT), "--home", str(self.home), *args],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return len(proc.stdout.encode("utf-8")), json.loads(proc.stdout)

        b_task_compact, d_task_compact = _run("task", "list", "--lead", "alpha")
        b_task_full, _ = _run("task", "list", "--lead", "alpha", "--full")
        b_task_all_full, _ = _run("task", "list", "--lead", "alpha", "--all", "--full")
        self.assertEqual(len(d_task_compact["tasks"]), 1)
        self.assertLess(b_task_compact, b_task_full)
        self.assertLess(b_task_compact, b_task_all_full)

        b_dec_compact, d_dec_compact = _run("decision", "list", "--lead", "alpha")
        b_dec_full, _ = _run("decision", "list", "--lead", "alpha", "--full")
        self.assertEqual(len(d_dec_compact["decisions"]), 2)
        self.assertLess(b_dec_compact, b_dec_full)

    def test_review_edge_cases_content_text_mixed_attachments_dedup_and_zero_str(self) -> None:
        # 1a. Empty string msg["text"] with non-empty string msg["content"] must preserve text
        m_str_content = compact_comm_history_message({"message_id": "m-str", "text": "", "content": "字符串正文"})
        self.assertEqual(m_str_content["text"], "字符串正文")

        # 1b. Non-empty text alongside top-level non-text media fields (msgtype/image/mixed) must preserve content
        m_mixed = compact_comm_history_message({
            "message_id": "m-mix",
            "text": "请看下面截图",
            "msgtype": "mixed",
            "image": {"url": "https://cdn.example.com/pic.png", "empty": ""},
        })
        self.assertEqual(m_mixed["text"], "请看下面截图")
        self.assertEqual(m_mixed["content"], {"type": "mixed", "image": {"url": "https://cdn.example.com/pic.png"}})

        # 2. Attachment preserves error / skipped=True / skipped_reason, and omits skipped=False / empty error
        m_att_err = compact_comm_history_message({
            "message_id": "m-att",
            "attachments": [
                {"type": "file", "name": "huge.zip", "skipped": True, "skipped_reason": "exceeds_limit", "error": ""},
                {"type": "image", "name": "bad.png", "skipped": False, "error": "download_timeout", "skipped_reason": ""},
                {"type": "image", "name": "ok.png", "skipped": False, "error": "", "skipped_reason": ""},
            ],
        })
        self.assertEqual(
            m_att_err["attachments"],
            [
                {"type": "file", "name": "huge.zip", "skipped": True, "skipped_reason": "exceeds_limit"},
                {"type": "image", "name": "bad.png", "error": "download_timeout"},
                {"type": "image", "name": "ok.png"},
            ],
        )

        # 3. Duplicate attachment lists deserialized separately (different object identities, equal values) are deduplicated
        deserialized = json.loads(json.dumps({
            "message_id": "m-dup",
            "text": "双挂载附件",
            "attachments": [{"type": "file", "name": "report.pdf", "size": 1024}],
            "content": {
                "type": "text",
                "text": "双挂载附件",
                "attachments": [
                    {"type": "file", "name": "report.pdf", "size": 1024},
                    {"type": "image", "name": "extra.png", "size": 512},
                ],
            },
        }))
        m_dup = compact_comm_history_message(deserialized)
        self.assertEqual(
            m_dup["attachments"],
            [
                {"type": "file", "name": "report.pdf", "size": 1024},
                {"type": "image", "name": "extra.png", "size": 512},
            ],
        )

        # Identical deserialized lists on both msg and content produce single copy
        deserialized_same = json.loads(json.dumps({
            "message_id": "m-dup-same",
            "attachments": [{"type": "file", "name": "only.pdf", "size": 10}],
            "content": {"attachments": [{"type": "file", "name": "only.pdf", "size": 10}]},
        }))
        self.assertEqual(
            compact_comm_history_message(deserialized_same)["attachments"],
            [{"type": "file", "name": "only.pdf", "size": 10}],
        )

        # 4. Integer 0 is preserved as "0" instead of folded into ""
        self.assertEqual(compact_decision_option({"key": 0, "label": "零号方案"}), "0: 零号方案")
        m_zero = compact_comm_history_message({"message_id": 0, "sender_id": 0, "text": "zero"})
        self.assertEqual(m_zero["message_id"], "0")
        self.assertEqual(m_zero["sender_id"], "0")


if __name__ == "__main__":
    unittest.main()
