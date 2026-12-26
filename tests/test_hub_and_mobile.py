"""End-to-end tests for W4: Private Coordination Hub (`core/hub.py`),
Incremental Outbox Sync & 3-tier Privacy Domains (`core/outbox_sync.py`),
Cross-machine `Lease(epoch)`, High-SNR Merged Notifications (`core/notifications.py`),
and Mobile 4-zone API endpoints + P95 latency assertions.
"""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from core.errors import ERROR_LEASE_EXPIRED, KernelError
from core.hub import DevLeadHubServer
from core.notifications import (
    list_notifications,
    process_hub_event_for_notifications,
    record_notification,
)
from core.outbox_sync import (
    hub_lease_acquire,
    hub_lease_release,
    hub_lease_renew,
    hub_status,
    pull_events,
    push_outbox,
    sanitize_outbox_event,
    set_hub_domain_config,
    sync_with_hub,
)
from core.schema import open_db
from core.store import (
    append_outbox_event,
    complete_task,
    create_decision,
    create_task,
    finish_run,
    get_decision,
    get_task,
    list_deliveries,
    list_tasks,
    resolve_decision,
    start_run,
    update_task,
    upsert_instance,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_PATH = REPO_ROOT / "core" / "cli.py"


def _http_request(
    method: str,
    url: str,
    *,
    token: str | None = None,
    body: dict | None = None,
) -> tuple[int, dict]:
    headers = {"Accept": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8") if exc.fp else "{}"
        exc.close()
        return exc.code, json.loads(raw)


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(len(ordered) * 0.95) - 1))
    return ordered[idx]


class HubAndMobileTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dev-lead-w4-")
        self.root = Path(self._tmp.name)
        self.hub_dir = self.root / "hub-data"
        self.token = "w4-test-secret-token-987654321"
        self.server = DevLeadHubServer(("127.0.0.1", 0), data_dir=self.hub_dir, token=self.token)
        self.port = self.server.server_address[1]
        self.hub_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=3.0)
        self._tmp.cleanup()

    def test_01_bearer_token_auth_strict(self) -> None:
        code, body = _http_request("GET", f"{self.hub_url}/api/v1/health", token=None)
        self.assertEqual(code, 401)
        self.assertFalse(body["ok"])
        self.assertEqual(body["errorCode"], "UNAUTHORIZED")

        code, body = _http_request("GET", f"{self.hub_url}/api/v1/health", token="wrong-token")
        self.assertEqual(code, 401)
        self.assertEqual(body["errorCode"], "UNAUTHORIZED")

        code, body = _http_request("GET", f"{self.hub_url}/api/v1/health", token=self.token)
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["service"], "dev-lead-hub")
        self.assertEqual(body["cursor"], 0)

    def test_02_two_machines_bidirectional_outbox_sync_and_three_tier_privacy(self) -> None:
        mac_home = self.root / "mac-home"
        linux_home = self.root / "linux-home"
        mac_home.mkdir()
        linux_home.mkdir()

        protected_udid = "00008110-001A2B3C4D5E6F78"
        (mac_home / "local.md").write_text(
            f"# Local Rules\n受保护设备：{protected_udid}\n绝对禁止碰真机\n",
            encoding="utf-8",
        )

        mac_conn = open_db(mac_home)
        linux_conn = open_db(linux_home)
        try:
            # Configure 3 privacy domains on macOS host:
            # - private-lead: local_only (must NEVER leave machine)
            # - meta-lead:    metadata_only (sanitized title/status/counts only)
            # - shared-lead:  shared (portable collaboration, hard-redlines still stripped)
            set_hub_domain_config(
                mac_conn,
                default="metadata_only",
                instance_domains={
                    "private-lead": "local_only",
                    "meta-lead": "metadata_only",
                    "shared-lead": "shared",
                },
            )
            set_hub_domain_config(linux_conn, default="shared")

            upsert_instance(mac_conn, mac_home, "private-lead", workspace="/Users/alice/secret-repo")
            create_task(mac_conn, mac_home, "private-lead", "机密任务不可出机", task_id="t-priv-1")

            upsert_instance(mac_conn, mac_home, "meta-lead", workspace="/Users/alice/meta-repo")
            create_decision(
                mac_conn, mac_home, "meta-lead", "元数据域拍板",
                decision_id="P1",
                body="这段详细背景在 metadata_only 域下不应该被推出机",
                options=[{"key": "A", "label": "仅计数", "recommended": True}],
            )

            upsert_instance(mac_conn, mac_home, "shared-lead", workspace="/Users/alice/shared-repo")
            create_task(mac_conn, mac_home, "shared-lead", "修复跨机同步", task_id="t-shared-1", code="T1")
            create_decision(
                mac_conn, mac_home, "shared-lead", "是否发布灰度包",
                decision_id="P1",
                body=(
                    f"工作区 /Users/alice/work/secret 与设备 {protected_udid} 及 local.md 需脱敏\n"
                    "```python\nSECRET_CODE = 12345\n```\n"
                    "背景摘要第二行"
                ),
                options=[
                    {"key": "A", "label": "先灰度 10%", "detail": "风险可控", "recommended": True},
                    {"key": "B", "label": "暂缓发布", "detail": "等回归完成", "recommended": False},
                ],
            )
            # Inject an explicit raw outbox event containing all hard-redline fields to verify scrubbing.
            append_outbox_event(
                mac_conn,
                entity_type="task",
                entity_id="t-shared-1",
                op="updated",
                domain="shared",
                payload={
                    "leadName": "shared-lead",
                    "title": f"测试脱敏 {protected_udid} /Users/alice/private/file.py",
                    "workspace": "/Users/alice/private/repo",
                    "owner_cwd": "/Users/alice/private/wt",
                    "transcript": "full private conversation transcript",
                    "full_log": "giant raw log dump",
                    "source_code": "def secret(): pass",
                    "udid": protected_udid,
                    "local_md": "top secret local rules",
                    "summaryPath": "/Users/alice/abs/report.md",
                    "lifecycleState": "running",
                },
            )

            # Push from macOS to Hub
            push_res = push_outbox(mac_conn, self.hub_url, self.token, home=mac_home, host_id="mac-dev-1")
            self.assertTrue(push_res["ok"])
            self.assertGreaterEqual(push_res["pushedCount"], 4)
            self.assertGreaterEqual(push_res["localOnlySkippedCount"], 2)

            # Verify event_id idempotency on direct re-push
            sample_ev = sanitize_outbox_event(
                {
                    "event_id": "obx-idemp-fixed-1",
                    "host_id": "mac-dev-1",
                    "domain": "shared",
                    "entity_type": "task",
                    "entity_id": "t-shared-1",
                    "op": "updated",
                    "payload": {"leadName": "shared-lead", "title": "幂等测试"},
                },
                domain="shared",
                home=mac_home,
            )
            assert sample_ev is not None
            c1, r1 = _http_request("POST", f"{self.hub_url}/api/v1/events/push", token=self.token, body={"hostId": "mac-dev-1", "events": [sample_ev]})
            c2, r2 = _http_request("POST", f"{self.hub_url}/api/v1/events/push", token=self.token, body={"hostId": "mac-dev-1", "events": [sample_ev]})
            self.assertEqual(c1, 200)
            self.assertEqual(c2, 200)
            self.assertEqual(r1["acceptedCount"], 1)
            self.assertEqual(r2["acceptedCount"], 0)
            self.assertEqual(r2["deduplicatedCount"], 1)

            # Inspect Hub raw events: verify zero leak of local_only, protected UDID, abs paths, code, transcript, local.md
            _, pulled_all = _http_request("GET", f"{self.hub_url}/api/v1/events/pull?since=0&include_self=1", token=self.token)
            raw_dump = json.dumps(pulled_all, ensure_ascii=False)
            self.assertNotIn("private-lead", raw_dump)
            self.assertNotIn("机密任务不可出机", raw_dump)
            self.assertNotIn(protected_udid, raw_dump)
            self.assertNotIn("/Users/alice/", raw_dump)
            self.assertNotIn("SECRET_CODE", raw_dump)
            self.assertNotIn("full private conversation transcript", raw_dump)
            self.assertNotIn("giant raw log dump", raw_dump)
            self.assertNotIn("def secret(): pass", raw_dump)
            self.assertNotIn("top secret local rules", raw_dump)
            self.assertNotIn("这段详细背景在 metadata_only 域下不应该被推出机", raw_dump)

            # Pull onto Linux dev machine
            pull_res = pull_events(linux_conn, self.hub_url, self.token, home=linux_home, host_id="linux-cloud-1")
            self.assertTrue(pull_res["ok"])
            self.assertGreaterEqual(pull_res["appliedCount"], 4)
            self.assertIsNotNone(get_task(linux_conn, "t-shared-1"))
            self.assertIsNone(get_task(linux_conn, "t-priv-1"))
            linux_dec = get_decision(linux_conn, "shared-lead::P1")
            self.assertIsNotNone(linux_dec)
            assert linux_dec is not None
            self.assertEqual(len(linux_dec["options"]), 2)
            meta_dec = get_decision(linux_conn, "meta-lead::P1")
            self.assertIsNotNone(meta_dec)
            assert meta_dec is not None
            self.assertEqual(meta_dec["body"], "")

            # Linux updates task to awaiting_review and pushes back -> macOS pulls it
            update_task(linux_conn, linux_home, "t-shared-1", lifecycle_state="awaiting_review")
            sync_linux = sync_with_hub(linux_conn, self.hub_url, self.token, home=linux_home, host_id="linux-cloud-1")
            self.assertGreaterEqual(sync_linux["push"]["pushedCount"], 1)

            sync_mac = sync_with_hub(mac_conn, self.hub_url, self.token, home=mac_home, host_id="mac-dev-1")
            self.assertGreaterEqual(sync_mac["pull"]["appliedCount"], 1)
            mac_task = get_task(mac_conn, "t-shared-1")
            self.assertIsNotNone(mac_task)
            assert mac_task is not None
            self.assertEqual(mac_task["lifecycle_state"], "awaiting_review")
        finally:
            mac_conn.close()
            linux_conn.close()

    def test_03_cross_machine_lease_epoch_preemption_and_409_fence(self) -> None:
        # Host A acquires lease (epoch=1)
        l1 = hub_lease_acquire(
            self.hub_url, self.token,
            resource_type="task", resource_id="t-lease-1",
            owner_host="mac-dev-1", owner_session="sess-A", owner_lead="core", ttl_ms=60_000,
        )
        self.assertEqual(l1["lease"]["epoch"], 1)

        # Host B non-forced acquire fails with 409 LEASE_EXPIRED
        with self.assertRaises(KernelError) as ctx_conflict:
            hub_lease_acquire(
                self.hub_url, self.token,
                resource_type="task", resource_id="t-lease-1",
                owner_host="linux-cloud-1", owner_session="sess-B", owner_lead="core", ttl_ms=60_000,
            )
        self.assertEqual(ctx_conflict.exception.error_code, ERROR_LEASE_EXPIRED)
        self.assertEqual(ctx_conflict.exception.details.get("httpStatus"), 409)

        # Host B forces takeover -> epoch bumps monotonically to 2
        l2 = hub_lease_acquire(
            self.hub_url, self.token,
            resource_type="task", resource_id="t-lease-1",
            owner_host="linux-cloud-1", owner_session="sess-B", owner_lead="core", ttl_ms=60_000, force=True,
        )
        self.assertEqual(l2["lease"]["epoch"], 2)

        # Host A trying to renew or release with stale epoch=1 -> 409 LEASE_EXPIRED
        with self.assertRaises(KernelError) as ctx_renew:
            hub_lease_renew(
                self.hub_url, self.token,
                resource_type="task", resource_id="t-lease-1",
                epoch=1, owner_host="mac-dev-1", owner_session="sess-A",
            )
        self.assertEqual(ctx_renew.exception.error_code, ERROR_LEASE_EXPIRED)
        self.assertEqual(ctx_renew.exception.details.get("httpStatus"), 409)

        # Host A pushing an event tagged with stale epoch=1 -> 409 LEASE_EXPIRED
        code, body = _http_request(
            "POST",
            f"{self.hub_url}/api/v1/events/push",
            token=self.token,
            body={
                "hostId": "mac-dev-1",
                "events": [{
                    "event_id": "obx-stale-write-1",
                    "host_id": "mac-dev-1",
                    "domain": "shared",
                    "entity_type": "task",
                    "entity_id": "t-lease-1",
                    "op": "updated",
                    "epoch": 1,
                    "payload": {"leadName": "core", "title": "stale write"},
                }],
            },
        )
        self.assertEqual(code, 409)
        self.assertEqual(body["errorCode"], ERROR_LEASE_EXPIRED)

        # Host B pushing with current epoch=2 succeeds, then releases cleanly
        code_ok, body_ok = _http_request(
            "POST",
            f"{self.hub_url}/api/v1/events/push",
            token=self.token,
            body={
                "hostId": "linux-cloud-1",
                "events": [{
                    "event_id": "obx-fresh-write-2",
                    "host_id": "linux-cloud-1",
                    "domain": "shared",
                    "entity_type": "task",
                    "entity_id": "t-lease-1",
                    "op": "updated",
                    "epoch": 2,
                    "payload": {"leadName": "core", "title": "fresh write"},
                }],
            },
        )
        self.assertEqual(code_ok, 200)
        self.assertTrue(body_ok["ok"])
        rel = hub_lease_release(self.hub_url, self.token, resource_type="task", resource_id="t-lease-1", epoch=2)
        self.assertTrue(rel["released"])

    def test_04_notifications_high_snr_dedup_folding_and_self_heal_withdraw(self) -> None:
        # Routine progress events produce ZERO notifications
        conn = self.server.hub_store._conn
        res_routine = process_hub_event_for_notifications(
            conn, entity_type="task", entity_id="t-norm", op="created",
            payload={"leadName": "app", "title": "常规进展", "lifecycleState": "running"},
        )
        self.assertEqual(res_routine["action"], "ignored")
        self.assertIsNone(record_notification(conn, event_type="routine_progress", task_id="t-norm"))
        self.assertEqual(list_notifications(conn)["unreadCount"], 0)

        # Push 2 duplicate run_exception events (same task_id + event_type + state_version) + 1 awaiting_review + 1 decision
        ev_batch = [
            {
                "event_id": "ev-n1", "domain": "shared", "entity_type": "task", "entity_id": "t-err-1", "op": "updated",
                "payload": {"leadName": "app", "title": "编译失败", "lifecycleState": "failed", "stateVersion": "v1", "lastError": "exit 1"},
            },
            {
                "event_id": "ev-n2", "domain": "shared", "entity_type": "task", "entity_id": "t-err-1", "op": "updated",
                "payload": {"leadName": "app", "title": "编译失败", "lifecycleState": "failed", "stateVersion": "v1", "lastError": "exit 1"},
            },
            {
                "event_id": "ev-n3", "domain": "shared", "entity_type": "task", "entity_id": "t-rev-1", "op": "updated",
                "payload": {"leadName": "app", "title": "登录修复", "lifecycleState": "awaiting_review", "verificationLevel": "RUNTIME_VERIFIED", "stateVersion": "r1"},
            },
            {
                "event_id": "ev-n4", "domain": "shared", "entity_type": "decision", "entity_id": "dec-n1", "op": "created",
                "payload": {"leadName": "app", "decisionId": "P1", "key": "app::P1", "title": "切环境？", "status": "pending", "version": 1},
            },
        ]
        code, _ = _http_request("POST", f"{self.hub_url}/api/v1/events/push", token=self.token, body={"hostId": "mac-1", "events": ev_batch})
        self.assertEqual(code, 200)

        code_n, notifs = _http_request("GET", f"{self.hub_url}/api/v1/notifications", token=self.token)
        self.assertEqual(code_n, 200)
        # Deduped to 3 distinct notifications (t-err-1 folded with occurrenceCount=2)
        self.assertEqual(notifs["unreadCount"], 3)
        self.assertEqual(notifs["countsByType"]["run_exception"], 1)
        self.assertEqual(notifs["countsByType"]["ready_for_review"], 1)
        self.assertEqual(notifs["countsByType"]["decision_waiting"], 1)
        err_notif = next(n for n in notifs["notifications"] if n["taskId"] == "t-err-1")
        self.assertEqual(err_notif["occurrenceCount"], 2)

        # Heal task back to running & resolve decision -> notifications auto-withdraw
        heal_batch = [
            {
                "event_id": "ev-h1", "domain": "shared", "entity_type": "task", "entity_id": "t-err-1", "op": "updated",
                "payload": {"leadName": "app", "title": "编译失败", "lifecycleState": "running"},
            },
            {
                "event_id": "ev-h2", "domain": "shared", "entity_type": "task", "entity_id": "t-rev-1", "op": "delivered",
                "payload": {"leadName": "app", "title": "登录修复", "lifecycleState": "delivered"},
            },
            {
                "event_id": "ev-h3", "domain": "shared", "entity_type": "decision", "entity_id": "dec-n1", "op": "resolved",
                "payload": {"leadName": "app", "decisionId": "P1", "key": "app::P1", "status": "resolved", "version": 2},
            },
        ]
        code_h, _ = _http_request("POST", f"{self.hub_url}/api/v1/events/push", token=self.token, body={"hostId": "mac-1", "events": heal_batch})
        self.assertEqual(code_h, 200)
        _, notifs_after = _http_request("GET", f"{self.hub_url}/api/v1/notifications", token=self.token)
        self.assertEqual(notifs_after["unreadCount"], 0)

    def test_05_mobile_overview_submit_undo_resubmit_and_latency_p95(self) -> None:
        dev_home = self.root / "dev-mobile-home"
        dev_home.mkdir()
        conn = open_db(dev_home)
        try:
            set_hub_domain_config(conn, default="shared")
            upsert_instance(conn, dev_home, "app")
            t_fail = create_task(conn, dev_home, "app", "构建失败任务", task_id="t-fail-1", code="T1")
            run = start_run(conn, dev_home, t_fail["id"], session_id="s1")
            finish_run(conn, dev_home, run["run_id"], status="failed", error="clang exit 1")
            t_rev = create_task(conn, dev_home, "app", "待验收列表页", task_id="t-rev-1", code="T2")
            update_task(conn, dev_home, t_rev["id"], lifecycle_state="awaiting_review")
            dec = create_decision(
                conn, dev_home, "app", "是否开启新缓存策略？",
                decision_id="P1",
                body="背景第一行\n背景第二行\n背景第三行\n第四行应截断",
                options=[
                    {"key": "A", "label": "开启（推荐）", "detail": "命中率提升 30%", "recommended": True},
                    {"key": "B", "label": "保持现状", "detail": "零变更风险", "recommended": False},
                ],
            )
            push_outbox(conn, self.hub_url, self.token, home=dev_home, host_id="mac-main")

            # Verify 4-zone mobile overview
            code_ov, ov = _http_request("GET", f"{self.hub_url}/api/v1/mobile/overview", token=self.token)
            self.assertEqual(code_ov, 200)
            self.assertEqual(len(ov["decisionsWaiting"]), 1)
            self.assertEqual(len(ov["decisionsWaiting"][0]["briefLines"]), 3)
            self.assertEqual(ov["decisionsWaiting"][0]["recommendedOption"]["key"], "A")
            self.assertEqual(len(ov["exceptions"]), 1)
            self.assertEqual(len(ov["awaitingReview"]), 1)
            self.assertGreaterEqual(len(ov["allTasksByInstance"]), 1)

            # Mobile submit with idempotent requestId
            req_id = "req-mobile-001"
            code_s1, sub1 = _http_request(
                "POST", f"{self.hub_url}/api/v1/mobile/decisions/submit", token=self.token,
                body={"leadName": "app", "decisionId": "P1", "selectedOption": "开启（推荐）", "requestId": req_id, "expectedVersion": 1, "undoWindowMs": 5000},
            )
            self.assertEqual(code_s1, 200)
            self.assertFalse(sub1["idempotent"])
            self.assertEqual(sub1["deliveryState"], "queued")

            # Weak-network retry with SAME requestId is idempotent
            code_s2, sub2 = _http_request(
                "POST", f"{self.hub_url}/api/v1/mobile/decisions/submit", token=self.token,
                body={"leadName": "app", "decisionId": "P1", "selectedOption": "开启（推荐）", "requestId": req_id, "expectedVersion": 1, "undoWindowMs": 5000},
            )
            self.assertEqual(code_s2, 200)
            self.assertTrue(sub2["idempotent"])
            self.assertEqual(sub2["deliveryId"], sub1["deliveryId"])

            # 5s server undo then re-select option B
            code_u, undo_res = _http_request(
                "POST", f"{self.hub_url}/api/v1/mobile/decisions/undo", token=self.token,
                body={"deliveryId": sub1["deliveryId"], "reason": "changed_mind"},
            )
            self.assertEqual(code_u, 200)
            self.assertEqual(undo_res["deliveryState"], "undone")

            code_s3, sub3 = _http_request(
                "POST", f"{self.hub_url}/api/v1/mobile/decisions/submit", token=self.token,
                body={"leadName": "app", "decisionId": "P1", "selectedOption": "保持现状", "requestId": "req-mobile-002", "expectedVersion": undo_res["version"], "undoWindowMs": 5000},
            )
            self.assertEqual(code_s3, 200)
            self.assertEqual(sub3["deliveryState"], "queued")

            # Owning dev machine pulls the mobile decision delivery
            pull_res = pull_events(conn, self.hub_url, self.token, home=dev_home, host_id="mac-main")
            self.assertGreaterEqual(pull_res["appliedCount"], 1)
            deliveries = list_deliveries(conn, lead_name="app")
            self.assertTrue(any(d["delivery_id"] == sub3["deliveryId"] and d["option_id"] == "保持现状" for d in deliveries))

            # Measure P95 latency for 20 incremental syncs and 20 mobile decision submits
            sync_latencies_ms: list[float] = []
            mobile_latencies_ms: list[float] = []
            for i in range(20):
                t0 = time.perf_counter()
                create_decision(conn, dev_home, "app", f"延迟测速拍板 {i}", decision_id=f"P{10 + i}", options=[{"key": "A", "label": "确认", "recommended": True}])
                sync_with_hub(conn, self.hub_url, self.token, home=dev_home, host_id="mac-main")
                sync_latencies_ms.append((time.perf_counter() - t0) * 1000.0)

                t1 = time.perf_counter()
                c_m, _ = _http_request(
                    "POST", f"{self.hub_url}/api/v1/mobile/decisions/submit", token=self.token,
                    body={"leadName": "app", "decisionId": f"P{10 + i}", "selectedOption": "确认", "requestId": f"req-bench-{i}"},
                )
                self.assertEqual(c_m, 200)
                mobile_latencies_ms.append((time.perf_counter() - t1) * 1000.0)

            sync_p95 = _p95(sync_latencies_ms)
            mobile_p95 = _p95(mobile_latencies_ms)
            self.assertLessEqual(sync_p95, 3000.0, f"Outbox sync P95 {sync_p95:.2f}ms exceeded 3000ms")
            self.assertLessEqual(mobile_p95, 2000.0, f"Mobile submit P95 {mobile_p95:.2f}ms exceeded 2000ms")
            # Emit benchmark metrics cleanly when verbose
            if os.environ.get("DEV_LEAD_PRINT_BENCH") == "1":
                print(
                    f"[W4-BENCH] sync P50={statistics.median(sync_latencies_ms):.2f}ms P95={sync_p95:.2f}ms max={max(sync_latencies_ms):.2f}ms | "
                    f"mobile_submit P50={statistics.median(mobile_latencies_ms):.2f}ms P95={mobile_p95:.2f}ms max={max(mobile_latencies_ms):.2f}ms"
                )
        finally:
            conn.close()

    def test_06_cli_hub_subcommands(self) -> None:
        cli_home = self.root / "cli-home"
        cli_home.mkdir()
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}

        def run_cli(*args: str) -> dict:
            proc = subprocess.run(
                [sys.executable, str(CLI_PATH), "--home", str(cli_home), *args],
                capture_output=True, text=True, check=True, env=env,
            )
            return json.loads(proc.stdout)

        st = run_cli("hub", "status", "--hub-url", self.hub_url, "--token", self.token)
        self.assertTrue(st["ok"])
        dom = run_cli("hub", "domain-set", "--default", "shared")
        self.assertEqual(dom["domains"]["default"], "shared")
        run_cli("instance", "upsert", "--name", "cli-lead")
        run_cli("task", "create", "--lead", "cli-lead", "--title", "CLI同步测试")
        pushed = run_cli("hub", "push", "--hub-url", self.hub_url, "--token", self.token, "--host-id", "cli-host-1")
        self.assertGreaterEqual(pushed["pushedCount"], 2)
        acq = run_cli(
            "hub", "lease-acquire", "--hub-url", self.hub_url, "--token", self.token,
            "--resource-type", "worktree", "--resource-id", "wt-cli", "--owner-host", "cli-host-1",
        )
        self.assertEqual(acq["lease"]["epoch"], 1)
        rel = run_cli(
            "hub", "lease-release", "--hub-url", self.hub_url, "--token", self.token,
            "--resource-type", "worktree", "--resource-id", "wt-cli", "--epoch", "1",
        )
        self.assertTrue(rel["released"])


if __name__ == "__main__":
    unittest.main()
