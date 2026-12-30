"""Unit tests for PreToolUse Gate 3 cross-lead isolation vs shared DEV_LEAD_HOME entries."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import runtime  # noqa: E402
from core.extensions import (  # noqa: E402
    unregister_home_non_instance_provider,
    unregister_plugin_gate_evaluator,
)
from core.gate import evaluate_pre_tool_use  # noqa: E402
from core.schema import open_db  # noqa: E402
from core.store import claim_owner, upsert_instance  # noqa: E402
from core.utils import (  # noqa: E402
    HOME_NON_INSTANCE_ENTRIES,
    HOME_RUNTIME_FILES,
    HOME_SHARED_DIRS,
    HOME_SHARED_FILES,
    INSTANCE_DIR_MARKERS,
    is_non_instance_home_entry,
    is_valid_instance_name,
)


class TestGate3HomeIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name).resolve()
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "lead-a", scope="客户端研发")
            upsert_instance(conn, self.home, "lead-b", scope="后端服务")
            upsert_instance(conn, self.home, "meta-boss", role="meta", scope="全局大总管")
            claim_owner(conn, self.home, "lead-a", "sess-lead-a", harness="antigravity")
            claim_owner(conn, self.home, "lead-b", "sess-lead-b", harness="antigravity")
            claim_owner(conn, self.home, "meta-boss", "sess-meta", harness="antigravity")
        finally:
            conn.close()

        (self.home / "lead-b" / "reports" / "T1.summary.md").write_text("summary\n", encoding="utf-8")
        (self.home / "lead-b" / "reports" / "T1.md").write_text("full report\n", encoding="utf-8")
        (self.home / "lead-b" / "notes.md").write_text("private notes\n", encoding="utf-8")

        self.inbound_img = self.home / "wecom-inbound" / "2026-12-29" / "screenshot.png"
        self.inbound_img.parent.mkdir(parents=True, exist_ok=True)
        self.inbound_img.write_bytes(b"\x89PNG\r\n\x1a\n")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_ssot_non_instance_home_entry_and_reserved_instance_names(self) -> None:
        self.assertEqual(HOME_SHARED_FILES, frozenset({"preferences.md", "local.md"}))
        self.assertTrue({"dev-lead.sock", "dev-lead-runtime.sock", "dev-lead-channel.sock"} <= HOME_RUNTIME_FILES)
        self.assertNotIn("wecom-inbound", HOME_SHARED_DIRS)
        self.assertNotIn("wecom-bridge.json", HOME_RUNTIME_FILES)
        self.assertNotIn("wecom.json", HOME_RUNTIME_FILES)
        self.assertEqual(HOME_NON_INSTANCE_ENTRIES, HOME_SHARED_DIRS | HOME_SHARED_FILES | HOME_RUNTIME_FILES)
        for name in (
            "wecom-inbound",
            "WECOM-INBOUND",
            "custom-bridge.json",
            "plugins",
            "plugin-data",
            "library",
            "projects",
            "machines",
            "bin",
            "hub",
            "diagnostics",
            "backups",
            "archive",
            "_global",
            "preferences.md",
            "local.md",
            "preferences.conflict-20261229-120000.md",
            "PREFERENCES.CONFLICT-20261229-120000-1.MD",
            "dev-lead.sock",
            "dev-lead-runtime.sock",
            "DEV-LEAD-RUNTIME.SOCK",
            "dev-lead-channel.sock",
            "dev-lead-extra.sock",
            "wecom-bridge.json",
            "wecom.json",
            "dev-lead.db",
            "dev-lead.db-wal",
            "dev-lead.db.bak-v7",
            ".install-meta.json",
            ".rev",
            "",
        ):
            self.assertTrue(is_non_instance_home_entry(name), f"expected non-instance: {name!r}")

        for lead_name in ("lead-a", "lead-b", "meta-boss", "dev-lead-core", "大总管", "foo-inbound", "support-inbound"):
            self.assertFalse(is_non_instance_home_entry(lead_name), f"unexpected non-instance: {lead_name!r}")
            self.assertTrue(is_valid_instance_name(lead_name), f"expected valid instance name: {lead_name!r}")
        self.assertFalse(is_non_instance_home_entry("-inbound"))

        for reserved in ("hub", "HUB", "library", "Library", "plugins", "wecom-inbound", "preferences.md", "dev-lead.sock"):
            self.assertFalse(is_valid_instance_name(reserved), f"reserved name must be rejected: {reserved!r}")

        conn = open_db(self.home)
        try:
            with self.assertRaises(ValueError):
                upsert_instance(conn, self.home, "hub")
            with self.assertRaises(ValueError):
                upsert_instance(conn, self.home, "Library")
        finally:
            conn.close()

        for marker in ("state.md", "reports", "evidences", ".owner", ".owner.json"):
            self.assertIn(marker, INSTANCE_DIR_MARKERS)

    def test_meta_lead_wecom_inbound_upload_and_read_allowed(self) -> None:
        upload_cmd = f"wb-ops issue upload 7254 --image {self.inbound_img}"
        res_cmd = evaluate_pre_tool_use(
            self.home, "sess-meta", "antigravity", "run_command", {"CommandLine": upload_cmd},
        )
        self.assertEqual(res_cmd["decision"], "ALLOW", res_cmd)

        for tool, payload in (
            ("read_file", {"Path": str(self.inbound_img)}),
            ("view_file", {"AbsolutePath": str(self.inbound_img)}),
        ):
            res_read = evaluate_pre_tool_use(self.home, "sess-meta", "antigravity", tool, payload)
            self.assertEqual(res_read["decision"], "ALLOW", f"{tool}: {res_read}")

    def test_domain_lead_wecom_inbound_read_and_upload_allowed(self) -> None:
        res_read = evaluate_pre_tool_use(
            self.home, "sess-lead-a", "antigravity", "read_file", {"Path": str(self.inbound_img)},
        )
        self.assertEqual(res_read["decision"], "ALLOW", res_read)

        res_upload = evaluate_pre_tool_use(
            self.home,
            "sess-lead-a",
            "antigravity",
            "run_command",
            {"CommandLine": f"wb-ops issue upload 7254 --image {self.inbound_img}"},
        )
        self.assertEqual(res_upload["decision"], "ALLOW", res_upload)

        # Even in pure-kernel mode without runtime non-instance provider registered,
        # Gate 3 still allows `wecom-inbound` based on DB truth + disk instance markers.
        unregister_home_non_instance_provider()
        try:
            res_pure = evaluate_pre_tool_use(
                self.home, "sess-lead-a", "antigravity", "read_file", {"Path": str(self.inbound_img)},
            )
            self.assertEqual(res_pure["decision"], "ALLOW", res_pure)
        finally:
            runtime.register_runtime_providers()

    def test_shared_dirs_and_runtime_sockets_not_misclassified(self) -> None:
        for dirname in sorted(HOME_SHARED_DIRS):
            sample = self.home / dirname / "nested" / "item.txt"
            sample.parent.mkdir(parents=True, exist_ok=True)
            sample.write_text("shared\n", encoding="utf-8")

            for sid in ("sess-meta", "sess-lead-a"):
                r_read = evaluate_pre_tool_use(
                    self.home, sid, "antigravity", "read_file", {"Path": str(sample)},
                )
                self.assertEqual(r_read["decision"], "ALLOW", f"{sid} read {dirname}: {r_read}")
                r_cmd = evaluate_pre_tool_use(
                    self.home, sid, "antigravity", "run_command", {"CommandLine": f"ls {sample}"},
                )
                self.assertEqual(r_cmd["decision"], "ALLOW", f"{sid} ls {dirname}: {r_cmd}")

        # Even if a shared dir like `wecom-inbound` receives a file named `state.md`, it stays non-instance.
        inbound_state = self.home / "wecom-inbound" / "state.md"
        inbound_state.write_text("# user uploaded markdown\n", encoding="utf-8")
        for sid in ("sess-meta", "sess-lead-a"):
            r_inb = evaluate_pre_tool_use(
                self.home, sid, "antigravity", "read_file", {"Path": str(inbound_state)},
            )
            self.assertEqual(r_inb["decision"], "ALLOW", f"{sid} wecom-inbound/state.md: {r_inb}")

        # Sockets, runtime files, conflict backups, and DB backups must not trigger cross_lead_boundary.
        for filename in (
            "dev-lead.sock",
            "dev-lead-channel.sock",
            "dev-lead-runtime.sock",
            "dev-lead-future.sock",
            "wecom-bridge.json",
            "wecom.json",
            "preferences.md",
            "local.md",
            "preferences.conflict-20261229-120000.md",
            "dev-lead.db.bak-v7",
        ):
            target = self.home / filename
            target.write_text("{}\n", encoding="utf-8")
            for sid in ("sess-meta", "sess-lead-a"):
                r_sock = evaluate_pre_tool_use(
                    self.home, sid, "antigravity", "run_command", {"CommandLine": f"ls -l {target}"},
                )
                self.assertEqual(r_sock["decision"], "ALLOW", f"{sid} {filename}: {r_sock}")

    def test_future_unknown_non_instance_dir_without_markers_allowed(self) -> None:
        future_asset = self.home / "slack-inbound" / "2026-12-29" / "clip.png"
        future_asset.parent.mkdir(parents=True, exist_ok=True)
        future_asset.write_bytes(b"png")

        for sid in ("sess-meta", "sess-lead-a"):
            res = evaluate_pre_tool_use(
                self.home, sid, "antigravity", "run_command",
                {"CommandLine": f"wb-ops issue upload 7254 --image {future_asset}"},
            )
            self.assertEqual(res["decision"], "ALLOW", f"{sid} future shared dir: {res}")

    def test_legacy_db_instance_colliding_with_reserved_name_still_isolated(self) -> None:
        # Simulate a legacy DB that already registered an instance named `library` before reserved-name checks.
        conn = open_db(self.home)
        try:
            conn.execute(
                "INSERT INTO instances(name, role, scope, updated_at_text, created_at_ms, updated_at_ms) "
                "VALUES ('library', 'lead', 'legacy instance', '2026-12-29 12:00', 1, 1)"
            )
            conn.commit()
        finally:
            conn.close()

        lib_secret = self.home / "library" / "secret.md"
        lib_summary = self.home / "library" / "reports" / "R1.summary.md"
        lib_summary.parent.mkdir(parents=True, exist_ok=True)
        lib_secret.write_text("top secret\n", encoding="utf-8")
        lib_summary.write_text("summary\n", encoding="utf-8")

        for target in (str(lib_secret), str(self.home / "LIBRARY" / "secret.md")):
            for sid in ("sess-lead-a", "sess-meta"):
                res = evaluate_pre_tool_use(self.home, sid, "antigravity", "read_file", {"Path": target})
                self.assertEqual(res["decision"], "DENY", f"{sid} {target}: {res}")
                self.assertEqual(res["rule"], "cross_lead_boundary")
                self.assertEqual(res["target_lead"], "library")

        # Domain lead cannot read summary either; meta-lead may read-only summary, never write.
        self.assertEqual(
            evaluate_pre_tool_use(self.home, "sess-lead-a", "antigravity", "read_file", {"Path": str(lib_summary)})["rule"],
            "cross_lead_boundary",
        )
        self.assertEqual(
            evaluate_pre_tool_use(self.home, "sess-meta", "antigravity", "read_file", {"Path": str(lib_summary)})["decision"],
            "ALLOW",
        )
        self.assertEqual(
            evaluate_pre_tool_use(self.home, "sess-meta", "antigravity", "write_to_file", {"TargetFile": str(lib_summary)})["rule"],
            "cross_lead_boundary",
        )

    def test_case_variants_and_db_only_sibling_without_disk_dir_or_markers(self) -> None:
        # Registered in DB with `project=False`: no directory and no disk markers exist yet.
        conn = open_db(self.home)
        try:
            upsert_instance(conn, self.home, "ghost-lead", scope="尚未落盘", project=False)
        finally:
            conn.close()
        self.assertFalse((self.home / "ghost-lead").exists())

        # Both exact and uppercase path variants must be denied for DB-only sibling and marker-less lead-b paths.
        for path_str, expected_lead in (
            (str(self.home / "ghost-lead" / "secret.md"), "ghost-lead"),
            (str(self.home / "GHOST-LEAD" / "secret.md"), "ghost-lead"),
            (str(self.home / "LEAD-B" / "secret.md"), "lead-b"),
            (str(self.home / "Lead-B" / "notes.md"), "lead-b"),
        ):
            for sid in ("sess-lead-a", "sess-meta"):
                for tool, payload in (
                    ("read_file", {"Path": path_str}),
                    ("write_to_file", {"TargetFile": path_str}),
                    ("run_command", {"CommandLine": f"cat {path_str}"}),
                ):
                    res = evaluate_pre_tool_use(self.home, sid, "antigravity", tool, payload)
                    self.assertEqual(res["decision"], "DENY", f"{sid} {tool} {path_str}: {res}")
                    self.assertEqual(res["rule"], "cross_lead_boundary")
                    self.assertEqual(res["target_lead"], expected_lead)

        # Uppercase shared directory variants (even when `state.md` exists inside) must stay ALLOWED.
        (self.home / "wecom-inbound" / "state.md").write_text("# uploaded\n", encoding="utf-8")
        for path_str in (
            str(self.home / "WECOM-INBOUND" / "2026-12-29" / "screenshot.png"),
            str(self.home / "WECOM-INBOUND" / "state.md"),
        ):
            for sid in ("sess-meta", "sess-lead-a"):
                r_read = evaluate_pre_tool_use(self.home, sid, "antigravity", "read_file", {"Path": path_str})
                self.assertEqual(r_read["decision"], "ALLOW", f"{sid} read {path_str}: {r_read}")
                r_cmd = evaluate_pre_tool_use(
                    self.home, sid, "antigravity", "run_command",
                    {"CommandLine": f"wb-ops issue upload 7254 --image {path_str}"},
                )
                self.assertEqual(r_cmd["decision"], "ALLOW", f"{sid} upload {path_str}: {r_cmd}")

    def test_registered_sibling_lead_strictly_isolated(self) -> None:
        b_state = str(self.home / "lead-b" / "state.md")
        b_sum = str(self.home / "lead-b" / "reports" / "T1.summary.md")
        b_full = str(self.home / "lead-b" / "reports" / "T1.md")
        b_notes = str(self.home / "lead-b" / "notes.md")

        # Domain lead cannot read or write any path inside registered sibling lead.
        for tool, payload in (
            ("read_file", {"Path": b_state}),
            ("read_file", {"Path": b_sum}),
            ("read_file", {"Path": b_notes}),
            ("write_to_file", {"TargetFile": b_sum}),
            ("run_command", {"CommandLine": f"cat {b_notes}"}),
            ("run_command", {"CommandLine": f"wb-ops issue upload 7254 --image {b_notes}"}),
        ):
            res = evaluate_pre_tool_use(self.home, "sess-lead-a", "antigravity", tool, payload)
            self.assertEqual(res["decision"], "DENY", f"lead-a {tool} {payload}")
            self.assertEqual(res["rule"], "cross_lead_boundary")

        # Meta-lead may read-only `reports/*.summary.md`, never anything else or write.
        self.assertEqual(
            evaluate_pre_tool_use(self.home, "sess-meta", "antigravity", "read_file", {"Path": b_sum})["decision"],
            "ALLOW",
        )
        self.assertEqual(
            evaluate_pre_tool_use(
                self.home, "sess-meta", "antigravity", "run_command", {"CommandLine": f"cat {b_sum}"},
            )["decision"],
            "ALLOW",
        )
        for tool, payload in (
            ("read_file", {"Path": b_state}),
            ("read_file", {"Path": b_full}),
            ("read_file", {"Path": b_notes}),
            ("write_to_file", {"TargetFile": b_sum}),
            ("run_command", {"CommandLine": f"echo x >> {b_sum}"}),
            ("run_command", {"CommandLine": f"cat {b_state}"}),
        ):
            res = evaluate_pre_tool_use(self.home, "sess-meta", "antigravity", tool, payload)
            self.assertEqual(res["decision"], "DENY", f"meta {tool} {payload}")
            self.assertEqual(res["rule"], "cross_lead_boundary")

    def test_unregistered_disk_legacy_lead_dirs_strictly_isolated(self) -> None:
        # Each legacy dir has a different instance marker on disk and is NOT in DB `instances`.
        cases = [
            ("legacy-state", "state.md", False),
            ("foo-inbound", "state.md", False),
            ("legacy-reports", "reports", True),
            ("legacy-evidences", "evidences", True),
            ("legacy-owner", ".owner", False),
            ("legacy-owner-json", ".owner.json", False),
        ]
        for lead_name, marker, is_dir in cases:
            root = self.home / lead_name
            root.mkdir(parents=True, exist_ok=True)
            marker_path = root / marker
            if is_dir:
                marker_path.mkdir(parents=True, exist_ok=True)
            else:
                marker_path.write_text("marker\n", encoding="utf-8")
            note = root / "secret.md"
            note.write_text("secret\n", encoding="utf-8")
            summary = root / "reports" / "R1.summary.md"
            if marker == "reports":
                summary.parent.mkdir(parents=True, exist_ok=True)
                summary.write_text("summary\n", encoding="utf-8")

            # Domain lead blocked on both read and write.
            for tool, payload in (
                ("read_file", {"Path": str(note)}),
                ("write_to_file", {"TargetFile": str(note)}),
            ):
                res = evaluate_pre_tool_use(self.home, "sess-lead-a", "antigravity", tool, payload)
                self.assertEqual(res["decision"], "DENY", f"lead-a {lead_name} {tool}")
                self.assertEqual(res["rule"], "cross_lead_boundary")

            # Meta-lead blocked on non-summary read & all writes; allowed only on read-only reports/*.summary.md.
            r_meta_note = evaluate_pre_tool_use(
                self.home, "sess-meta", "antigravity", "read_file", {"Path": str(note)},
            )
            self.assertEqual(r_meta_note["decision"], "DENY", f"meta {lead_name} secret")
            self.assertEqual(r_meta_note["rule"], "cross_lead_boundary")

            if marker == "reports":
                r_meta_sum = evaluate_pre_tool_use(
                    self.home, "sess-meta", "antigravity", "read_file", {"Path": str(summary)},
                )
                self.assertEqual(r_meta_sum["decision"], "ALLOW", f"meta {lead_name} summary read")
                r_meta_write = evaluate_pre_tool_use(
                    self.home, "sess-meta", "antigravity", "write_to_file", {"TargetFile": str(summary)},
                )
                self.assertEqual(r_meta_write["decision"], "DENY", f"meta {lead_name} summary write")
                self.assertEqual(r_meta_write["rule"], "cross_lead_boundary")

    def test_disk_instance_dir_lstat_oserror_fails_closed(self) -> None:
        unreadable_dir = self.home / "opaque-dir"
        unreadable_dir.mkdir(parents=True, exist_ok=True)
        target = unreadable_dir / "file.txt"
        target.write_text("data\n", encoding="utf-8")

        real_lstat = os.lstat

        def _deny_opaque_marker(path: os.PathLike[str] | str, *args: object, **kwargs: object) -> os.stat_result:
            p = Path(path)
            if p.parent == unreadable_dir and p.name in INSTANCE_DIR_MARKERS:
                raise PermissionError("permission denied")
            return real_lstat(path, *args, **kwargs)  # type: ignore[arg-type]

        with mock.patch("core.gate.os.lstat", side_effect=_deny_opaque_marker):
            for sid in ("sess-lead-a", "sess-meta"):
                res = evaluate_pre_tool_use(
                    self.home, sid, "antigravity", "read_file", {"Path": str(target)},
                )
                self.assertEqual(res["decision"], "DENY", f"{sid} opaque-dir OSError must fail closed: {res}")
                self.assertEqual(res["rule"], "cross_lead_boundary")

    def test_traversal_and_symlink_from_shared_dir_to_sibling_still_denied(self) -> None:
        traversal_state = str(self.home / "wecom-inbound" / ".." / "lead-b" / "state.md")
        traversal_notes = str(self.home / "wecom-inbound" / ".." / "lead-b" / "notes.md")
        for sid in ("sess-meta", "sess-lead-a"):
            for tool, payload in (
                ("read_file", {"Path": traversal_state}),
                ("run_command", {"CommandLine": f"cat {traversal_state}"}),
                ("run_command", {"CommandLine": f"wb-ops issue upload 7254 --image {traversal_notes}"}),
            ):
                res = evaluate_pre_tool_use(self.home, sid, "antigravity", tool, payload)
                self.assertEqual(res["decision"], "DENY", f"{sid} {tool} traversal: {res}")
                self.assertEqual(res["rule"], "cross_lead_boundary")

        link_path = self.home / "wecom-inbound" / "escape.md"
        try:
            os.symlink(self.home / "lead-b" / "state.md", link_path)
        except OSError:
            return
        for sid in ("sess-meta", "sess-lead-a"):
            for tool, payload in (
                ("read_file", {"Path": str(link_path)}),
                ("run_command", {"CommandLine": f"wb-ops issue upload 7254 --image {link_path}"}),
            ):
                res = evaluate_pre_tool_use(self.home, sid, "antigravity", tool, payload)
                self.assertEqual(res["decision"], "DENY", f"{sid} {tool} symlink escape: {res}")
                self.assertEqual(res["rule"], "cross_lead_boundary")

    def test_gate2_db_and_state_protection_unaffected(self) -> None:
        for target in (
            self.home / "dev-lead.db",
            self.home / "dev-lead.db-wal",
            self.home / "lead-a" / "state.md",
        ):
            res = evaluate_pre_tool_use(
                self.home, "sess-lead-a", "antigravity", "write_to_file", {"TargetFile": str(target)},
            )
            self.assertEqual(res["decision"], "DENY", f"Gate 2 write {target}")
            self.assertEqual(res["rule"], "readonly_projection")

    def test_pure_kernel_unregistered_plugin_gate_fail_closed_and_fail_open(self) -> None:
        conn = open_db(self.home)
        try:
            conn.execute(
                "INSERT INTO plugins (id, version, source_layer, root_path, manifest_json, "
                "failure_policy, status, installed_at_ms, updated_at_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "builtin.test-closed-gate",
                    "1.0.0",
                    "builtin",
                    str(self.home / "plugins" / "closed"),
                    '{"id":"builtin.test-closed-gate","failurePolicy":"fail_closed","contributes":{"gateRules":[{"id":"r1"}]}}',
                    "fail_closed",
                    "enabled",
                    1000,
                    1000,
                ),
            )
            conn.execute(
                "INSERT INTO plugins (id, version, source_layer, root_path, manifest_json, "
                "failure_policy, status, installed_at_ms, updated_at_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "builtin.test-open-gate",
                    "1.0.0",
                    "builtin",
                    str(self.home / "plugins" / "open"),
                    '{"id":"builtin.test-open-gate","failurePolicy":"fail_open","rules":[{"id":"r2"}]}',
                    "fail_open",
                    "enabled",
                    1000,
                    1000,
                ),
            )
            conn.commit()
        finally:
            conn.close()

        unregister_plugin_gate_evaluator()
        try:
            # 1) Enabled fail_closed gate plugin MUST fail-closed (never silently ALLOW)
            res_closed = evaluate_pre_tool_use(
                self.home, "sess-lead-a", "antigravity", "run_command", {"CommandLine": "git status"},
            )
            self.assertEqual(res_closed["decision"], "DENY", res_closed)
            self.assertEqual(res_closed["rule"], "plugin_gate_unavailable")
            self.assertIn("builtin.test-closed-gate", res_closed.get("plugin_ids") or [])

            # 2) Only enabled fail_open gate plugin -> ALLOW with explicit warning
            conn = open_db(self.home)
            try:
                conn.execute("UPDATE plugins SET status = 'disabled' WHERE id = 'builtin.test-closed-gate'")
                conn.commit()
            finally:
                conn.close()

            res_open = evaluate_pre_tool_use(
                self.home, "sess-lead-a", "antigravity", "run_command", {"CommandLine": "git status"},
            )
            self.assertEqual(res_open["decision"], "ALLOW", res_open)
            warnings = res_open.get("warnings") or []
            self.assertTrue(
                any(w.get("pluginId") == "builtin.test-open-gate" and w.get("rule") == "plugin_gate_unavailable" for w in warnings),
                warnings,
            )
        finally:
            runtime.register_runtime_providers()

    def test_pure_kernel_unregistered_non_instance_provider_falls_back_to_db_builtin_inbound_dir(self) -> None:
        conn = open_db(self.home)
        try:
            conn.execute(
                "INSERT INTO plugins (id, version, source_layer, root_path, manifest_json, "
                "failure_policy, status, installed_at_ms, updated_at_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "builtin.test-channel",
                    "1.0.0",
                    "builtin",
                    str(self.home / "plugins" / "ch"),
                    '{"id":"builtin.test-channel","contributes":{"channels":[{"id":"wecom","inboundDir":"wecom-inbound"}]}}',
                    "fail_open",
                    "enabled",
                    1000,
                    1000,
                ),
            )
            conn.commit()

            inbound_state = self.home / "wecom-inbound" / "state.md"
            inbound_state.write_text("# uploaded note\n", encoding="utf-8")

            unregister_home_non_instance_provider()
            try:
                self.assertTrue(is_non_instance_home_entry("wecom-inbound", conn=conn))
                self.assertTrue(is_non_instance_home_entry("WECOM-INBOUND", conn=conn))
                self.assertFalse(is_non_instance_home_entry("lead-b", conn=conn))
                for sid in ("sess-meta", "sess-lead-a"):
                    res = evaluate_pre_tool_use(
                        self.home, sid, "antigravity", "read_file", {"Path": str(inbound_state)}, conn=conn,
                    )
                    self.assertEqual(res["decision"], "ALLOW", f"{sid} pure-kernel DB inboundDir fallback: {res}")
            finally:
                runtime.register_runtime_providers()
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
