#!/usr/bin/env python3
"""Tests for the 4-layer orthogonal rule architecture and per-instance roles/rules.

Covers:
  - 4-layer rule loading, ENV > local.md > preferences.md priority, line-safe truncation
  - Pure-filesystem git main repo & git worktree `.dev-lead.local.md` inheritance and override
  - Hook recovery anchor deduplication (`rules_md`) + 4-key incremental sync on normal turns
  - Gate 3 allowing `local.md` + `protected-device-guard` combining `local.md` and `preferences.md`
  - Schema v2 -> v3 idempotent migration + 0600 hot backup, CLI `--rules`/`--rules-file`, `state.md` projection
  - `sync.v1` syncing `rules_md`, preserving local rules against legacy snapshots, never syncing `local.md`
  - `check-standards.py --staged` blocking `.dev-lead.local.md`
"""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK_PATH = REPO_ROOT / "hooks" / "dev-lead-hook.py"
CLI_PATH = REPO_ROOT / "runtime" / "cli.py"
CHECKER_PATH = REPO_ROOT / "scripts" / "check-standards.py"
GUARD_PATH = REPO_ROOT / "plugins" / "builtin" / "protected-device-guard" / "entry.py"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import core  # noqa: E402
import runtime  # noqa: E402
from runtime.plugins.effects import PluginReadView  # noqa: E402
from core.schema import CORE_DDL_STATEMENTS, PLUGIN_DDL_STATEMENTS  # noqa: E402
from hooks import messages as hm  # noqa: E402
from plugins.extensions.sync import apply_remote_snapshot, build_envelope, export_snapshot, merge_snapshots  # noqa: E402


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _append_jsonl(path: Path, entry: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True, text=True, check=True,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    return proc.stdout.strip()


def _create_v2_database(home: Path) -> Path:
    """Create a realistic Schema v2 database (no `instances.rules_md` column)."""
    home.mkdir(parents=True, exist_ok=True)
    db_path = home / core.DB_FILENAME
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    for stmt in CORE_DDL_STATEMENTS + PLUGIN_DDL_STATEMENTS:
        conn.execute(stmt)
    conn.execute("PRAGMA user_version=2")
    conn.execute(
        "INSERT INTO meta_kv(key, value, updated_at_ms) VALUES "
        "('schema_version', '2', 1000), ('min_reader_schema_version', '1', 1000), ('rev', '5', 1000)"
    )
    conn.execute(
        "INSERT INTO instances(name, role, scope, created_at_ms, updated_at_ms) "
        "VALUES ('legacy-lead', 'lead', 'keep-me', 1000, 1000)"
    )
    conn.close()
    return db_path


class TestRuleLayersAndGitWorktrees(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.home = self.root / "dev-lead-home"
        self.home.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_four_layer_collection_priority_and_line_safe_truncation(self) -> None:
        (self.home / "preferences.md").write_text("# Global\n- 回复风格：cat-plain\n", encoding="utf-8")
        (self.home / "local.md").write_text("# Local\n- 回复风格：minimal\n- 本机设备：pixel-9\n", encoding="utf-8")

        # Priority: DEV_LEAD_STYLE > local.md > preferences.md > default
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DEV_LEAD_STYLE", None)
            self.assertEqual(
                hm.resolve_reply_style("- 回复风格：cat-plain", local_text="- 回复风格：minimal"),
                hm.STYLE_MINIMAL,
            )
            self.assertEqual(
                hm.resolve_reply_style("- 回复风格：cat-plain", local_text="- 本机无风格项"),
                hm.STYLE_CAT_PLAIN,
            )
        with mock.patch.dict(os.environ, {"DEV_LEAD_STYLE": "cat-latex"}, clear=False):
            self.assertEqual(
                hm.resolve_reply_style("- 回复风格：cat-plain", local_text="- 回复风格：minimal"),
                hm.STYLE_CAT_LATEX,
            )

        # Line-safe truncation preserves complete lines and appends truncation notice.
        long_file = self.root / "long.md"
        long_file.write_text("line-1-alpha\nline-2-beta\nline-3-gamma\nline-4-delta\n", encoding="utf-8")
        doc = core.read_bounded_text(long_file, max_chars=26)
        self.assertTrue(doc["exists"])
        self.assertTrue(doc["truncated"])
        self.assertIn("line-1-alpha\nline-2-beta", doc["text"])
        self.assertNotIn("line-3-gamma", doc["text"])
        self.assertIn("内容过长已截断", doc["text"])

        # Collect all 4 layers together with custom instance rules.
        project = self.root / "plain-proj"
        project.mkdir()
        (project / ".dev-lead.md").write_text("# Project Shared\nUse pytest.\n", encoding="utf-8")
        (project / ".dev-lead.local.md").write_text("# Project Local\nUse staging.\n", encoding="utf-8")
        layers = core.collect_rule_layers(
            self.home,
            cwd=project,
            instance={"name": "sec-reviewer", "rules_md": "你是安全审查官，只输出高危漏洞。"},
        )
        self.assertIn("cat-plain", layers["preferences"]["text"])
        self.assertIn("pixel-9", layers["local"]["text"])
        self.assertIn("Use pytest.", layers["repo"]["shared"]["text"])
        self.assertIn("Use staging.", layers["repo"]["local"]["text"])
        self.assertIn("安全审查官", layers["instance"]["text"])
        self.assertTrue(layers["repo"]["hash"])

    def test_git_worktree_inherits_main_local_rules_and_allows_subworktree_override_without_subprocess(self) -> None:
        main_repo = self.root / "main-repo"
        wt_dir = self.root / "wt-feature"
        main_repo.mkdir()
        _git(main_repo, "init", "-b", "main")
        (main_repo / "README.md").write_text("hello\n", encoding="utf-8")
        (main_repo / ".dev-lead.md").write_text("# Shared repo rules\n", encoding="utf-8")
        (main_repo / ".dev-lead.local.md").write_text("# Main repo personal rules\n", encoding="utf-8")
        _git(main_repo, "add", "README.md", ".dev-lead.md")
        _git(main_repo, "-c", "user.name=Test", "-c", "user.email=t@example.com", "commit", "-m", "init")
        _git(main_repo, "worktree", "add", "-b", "feat-x", str(wt_dir))

        nested = wt_dir / "src" / "pkg"
        nested.mkdir(parents=True)

        # Pure filesystem resolution: forbid any subprocess execution during lookup.
        with mock.patch("subprocess.run", side_effect=AssertionError("must not spawn subprocess")), \
             mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn subprocess")):
            wt_root, resolved_main = core.resolve_git_roots(nested)
            self.assertEqual(wt_root, wt_dir)
            self.assertEqual(resolved_main, main_repo)

            repo_doc = core.load_repo_rules(nested)
            self.assertTrue(repo_doc["shared"]["exists"])
            self.assertTrue(repo_doc["local"]["exists"])
            self.assertTrue(repo_doc["inherited_local_from_main"])
            self.assertIn("Main repo personal rules", repo_doc["local"]["text"])

            # Sub-worktree local override takes precedence over main repo's `.dev-lead.local.md`.
            (wt_dir / ".dev-lead.local.md").write_text("# Worktree specific override\n", encoding="utf-8")
            override_doc = core.load_repo_rules(nested)
            self.assertFalse(override_doc["inherited_local_from_main"])
            self.assertIn("Worktree specific override", override_doc["local"]["text"])
            self.assertNotEqual(repo_doc["hash"], override_doc["hash"])


class TestHookIncrementalSyncAndGate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.home = self.root / "dev-lead"
        self.art = self.root / "brain"
        self.tr = self.art / ".system_generated" / "logs" / "transcript.jsonl"
        self.mod = _load_module("dev_lead_hook_layers_test", HOOK_PATH)
        self.guard = _load_module("protected_device_guard_layers_test", GUARD_PATH)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _pre_inv(self, *, conv_id: str, last_input: str, cwd: Path, step: int) -> dict:
        _append_jsonl(self.tr, {"step_index": step, "type": "USER_INPUT", "content": last_input})
        return self.mod.process_hook_payload(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": conv_id,
                "artifactDirectoryPath": str(self.art),
                "transcriptPath": str(self.tr),
                "lastUserInput": last_input,
                "cwd": str(cwd),
            },
            home=self.home,
        )

    def _extract_msgs(self, res: dict) -> list[str]:
        return [
            step["systemMessage"]["systemMessage"]
            for step in (res.get("injectSteps") or [])
            if "systemMessage" in step
        ]

    def test_recovery_no_duplicate_rules_and_four_key_incremental_sync(self) -> None:
        repo_a = self.root / "repo-a"
        repo_b = self.root / "repo-b"
        plain_dir = self.root / "plain"
        for d in (repo_a, repo_b, plain_dir):
            d.mkdir()
        (repo_a / ".dev-lead.md").write_text("Repo A rule: run make test", encoding="utf-8")
        (repo_b / ".dev-lead.md").write_text("Repo B rule: run cargo test", encoding="utf-8")

        conn = core.open_db(self.home)
        try:
            core.upsert_instance(conn, self.home, "reviewer", rules_md="UNIQUE_RULE_MARKER: only report P0 issues")
        finally:
            conn.close()
        (self.home / "local.md").write_text("LOCAL_RULE_V1: avoid lab phone", encoding="utf-8")

        # Initial takeover recovery injects local + repo + state.md (with rules_md only ONCE).
        res0 = self._pre_inv(conv_id="conv-1", last_input="/dev-lead reviewer", cwd=repo_a, step=0)
        msgs0 = self._extract_msgs(res0)
        self.assertEqual(len(msgs0), 1)
        self.assertIn("LOCAL_RULE_V1", msgs0[0])
        self.assertIn("Repo A rule", msgs0[0])
        self.assertEqual(msgs0[0].count("UNIQUE_RULE_MARKER"), 1)

        # Unchanged normal turn -> zero injection.
        res1 = self._pre_inv(conv_id="conv-1", last_input="继续看进度", cwd=repo_a, step=1)
        self.assertEqual(self._extract_msgs(res1), [])

        # Edit only local.md -> pushes ONLY local rule sync.
        (self.home / "local.md").write_text("LOCAL_RULE_V2: new mac path", encoding="utf-8")
        res2 = self._pre_inv(conv_id="conv-1", last_input="下一轮", cwd=repo_a, step=2)
        msgs2 = self._extract_msgs(res2)
        self.assertEqual(len(msgs2), 1)
        self.assertIn("[dev-lead 本机规则同步]", msgs2[0])
        self.assertIn("LOCAL_RULE_V2", msgs2[0])

        # Switch cwd across repos -> pushes ONLY repo rule sync.
        res3 = self._pre_inv(conv_id="conv-1", last_input="切到仓库 B", cwd=repo_b, step=3)
        msgs3 = self._extract_msgs(res3)
        self.assertEqual(len(msgs3), 1)
        self.assertIn("[dev-lead 仓库规则同步]", msgs3[0])
        self.assertIn("Repo B rule", msgs3[0])

        # Update instance rules_md -> pushes ONLY instance rule sync.
        conn = core.open_db(self.home)
        try:
            core.upsert_instance(conn, self.home, "reviewer", rules_md="INSTANCE_RULE_V2: focus on SQLi")
        finally:
            conn.close()
        res4 = self._pre_inv(conv_id="conv-1", last_input="按新角色审", cwd=repo_b, step=4)
        msgs4 = self._extract_msgs(res4)
        self.assertEqual(len(msgs4), 1)
        self.assertIn("[dev-lead 实例规则同步]", msgs4[0])
        self.assertIn("INSTANCE_RULE_V2", msgs4[0])

        # Leaving repo to plain dir + clearing local.md notifies cleared layers cleanly.
        (self.home / "local.md").unlink()
        res5 = self._pre_inv(conv_id="conv-1", last_input="切走", cwd=plain_dir, step=5)
        msgs5 = self._extract_msgs(res5)
        self.assertEqual(len(msgs5), 2)
        self.assertTrue(any("local.md` 已清空或移除" in m for m in msgs5))
        self.assertTrue(any("当前目录无仓库规则文件" in m for m in msgs5))

    def test_gate3_allows_local_md_and_device_guard_overlays_local_and_prefs(self) -> None:
        conn = core.open_db(self.home)
        try:
            core.upsert_instance(conn, self.home, "alpha")
            core.upsert_instance(conn, self.home, "beta")
            core.claim_owner(conn, self.home, "alpha", "sid-alpha", bind=True)
            core.bind_session(conn, self.home, "sid-alpha", "alpha")
        finally:
            conn.close()

        # Gate 3 allows reading/writing `<home>/local.md` while blocking `<home>/beta/`.
        allow_local = core.evaluate_pre_tool_use(
            self.home, "sid-alpha", "antigravity", "write_to_file",
            {"TargetFile": str(self.home / "local.md")},
        )
        self.assertEqual(allow_local["decision"], "ALLOW")
        deny_other = core.evaluate_pre_tool_use(
            self.home, "sid-alpha", "antigravity", "view_file",
            {"AbsolutePath": str(self.home / "beta" / "state.md")},
        )
        self.assertEqual(deny_other["decision"], "DENY")
        self.assertEqual(deny_other["rule"], "cross_lead_boundary")

        # protected-device-guard reads local.md first and unions targets with preferences.md.
        (self.home / "local.md").write_text("## 受保护设备\n- 严禁操作 `LOCAL-UDID-99`\n", encoding="utf-8")
        (self.home / "preferences.md").write_text("## 受保护设备\n- 保护 `PREF-HOST-88`\n", encoding="utf-8")
        conn = core.open_db(self.home)
        try:
            view = PluginReadView(
                conn,
                self.home,
                {"id": "builtin.protected-device-guard", "config": {}, "manifest": {}},
            )
            self.assertIn("LOCAL-UDID-99", view.read_local())

            res_local = self.guard.check_gate(
                view, {"command": "adb -s LOCAL-UDID-99 install app.apk"},
            )
            self.assertEqual(res_local["decision"], "DENY")

            res_pref = self.guard.check_gate(
                view, {"command": "ssh root@PREF-HOST-88 reboot"},
            )
            self.assertEqual(res_pref["decision"], "DENY")

            res_ok = self.guard.check_gate(
                view, {"command": "adb devices"},
            )
            self.assertEqual(res_ok["decision"], "ALLOW")
        finally:
            conn.close()


class TestSchemaV3CliSyncAndStandards(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.home_a = self.root / "home-a"
        self.home_b = self.root / "home-b"
        self.home_a.mkdir(parents=True, exist_ok=True)
        self.home_b.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(self, home: Path, *args: str, stdin_text: str | None = None, expect_ok: bool = True) -> dict:
        proc = subprocess.run(
            [sys.executable, str(CLI_PATH), *args, "--home", str(home)],
            input=stdin_text, capture_output=True, text=True, check=False,
        )
        if expect_ok:
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
            return json.loads(proc.stdout)
        self.assertNotEqual(proc.returncode, 0)
        return {"stderr": proc.stderr, "stdout": proc.stdout, "returncode": proc.returncode}

    def test_v2_to_v3_idempotent_migration_hot_backup_cli_and_projection(self) -> None:
        _create_v2_database(self.home_a)
        conn = core.open_db(self.home_a)
        try:
            self.assertEqual(int(conn.execute("PRAGMA user_version").fetchone()[0]), core.SCHEMA_VERSION)
            cols = {row[1] for row in conn.execute("PRAGMA table_info(instances)").fetchall()}
            self.assertIn("rules_md", cols)
            inst = core.get_instance(conn, "legacy-lead")
            assert inst is not None
            self.assertEqual(inst["scope"], "keep-me")
            self.assertEqual(inst["rules_md"], "")
        finally:
            conn.close()

        # Hot backup dev-lead.db.bak-v2 exists with 0600 permissions and user_version == 2.
        bak = self.home_a / "dev-lead.db.bak-v2"
        self.assertTrue(bak.is_file())
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(bak.stat().st_mode), 0o600)
        bak_conn = sqlite3.connect(str(bak))
        try:
            self.assertEqual(int(bak_conn.execute("PRAGMA user_version").fetchone()[0]), 2)
        finally:
            bak_conn.close()

        # Idempotent migration when rules_md column already exists but user_version was reset to 2.
        raw_conn = sqlite3.connect(str(self.home_a / core.DB_FILENAME), isolation_level=None)
        try:
            raw_conn.execute("PRAGMA user_version=2")
        finally:
            raw_conn.close()
        conn2 = core.open_db(self.home_a)
        try:
            self.assertEqual(int(conn2.execute("PRAGMA user_version").fetchone()[0]), core.SCHEMA_VERSION)
        finally:
            conn2.close()

        # CLI `--rules`, `--rules-file`, `--rules-file -`, state.md projection & overview hasRules.
        res1 = self._run_cli(self.home_a, "instance", "upsert", "--name", "legacy-lead", "--rules", "角色：发布守门人")
        self.assertEqual(res1["instance"]["rules_md"], "角色：发布守门人")
        state_txt = (self.home_a / "legacy-lead" / "state.md").read_text(encoding="utf-8")
        self.assertIn("## 专属角色与规则\n角色：发布守门人", state_txt)

        rules_file = self.root / "role.md"
        rules_file.write_text("- 只关注性能回归\n- 禁止引入新依赖\n", encoding="utf-8")
        res2 = self._run_cli(self.home_a, "instance", "upsert", "--name", "legacy-lead", "--rules-file", str(rules_file))
        self.assertIn("只关注性能回归", res2["instance"]["rules_md"])

        res3 = self._run_cli(
            self.home_a, "instance", "upsert", "--name", "legacy-lead", "--rules-file", "-",
            stdin_text="通过 stdin 写入的专属规则",
        )
        self.assertEqual(res3["instance"]["rules_md"], "通过 stdin 写入的专属规则")

        ov = runtime.build_overview_snapshot(self.home_a)
        by_name = {item["name"]: item for item in ov["instances"]}
        self.assertTrue(by_name["legacy-lead"]["hasRules"])

        # Clear rules omits section and sets hasRules=False.
        self._run_cli(self.home_a, "instance", "upsert", "--name", "legacy-lead", "--rules", "")
        state_cleared = (self.home_a / "legacy-lead" / "state.md").read_text(encoding="utf-8")
        self.assertNotIn("## 专属角色与规则", state_cleared)
        ov2 = runtime.build_overview_snapshot(self.home_a)
        by_name2 = {item["name"]: item for item in ov2["instances"]}
        self.assertFalse(by_name2["legacy-lead"]["hasRules"])

    def test_sync_v1_syncs_rules_md_preserves_legacy_and_never_exports_local_md(self) -> None:
        (self.home_a / "preferences.md").write_text("# Shared prefs\n", encoding="utf-8")
        (self.home_a / "local.md").write_text("TOP_SECRET_LOCAL_ONLY_TOKEN\n", encoding="utf-8")
        conn_a = core.open_db(self.home_a)
        try:
            core.upsert_instance(conn_a, self.home_a, "alpha", scope="后端", rules_md="专注 API 兼容审查", updated_at_ms=2000)
            env_a = export_snapshot(conn_a, self.home_a, now_ms_val=3000)
        finally:
            conn_a.close()

        # `local.md` content must never appear anywhere in exported snapshot.
        raw_json = json.dumps(env_a, ensure_ascii=False)
        self.assertNotIn("TOP_SECRET_LOCAL_ONLY_TOKEN", raw_json)
        self.assertEqual(env_a["payload"]["instances"][0]["rules_md"], "专注 API 兼容审查")

        # Machine B pulls snapshot and receives `rules_md` + projected `state.md`.
        conn_b = core.open_db(self.home_b)
        try:
            res_b = apply_remote_snapshot(conn_b, self.home_b, env_a, now_ms_val=4000)
            self.assertTrue(res_b["ok"])
            inst_b = core.get_instance(conn_b, "alpha")
            assert inst_b is not None
            self.assertEqual(inst_b["rules_md"], "专注 API 兼容审查")
            self.assertIn("专注 API 兼容审查", (self.home_b / "alpha" / "state.md").read_text(encoding="utf-8"))

            # Legacy remote snapshot (newer timestamp, but missing `rules_md` key) MUST NOT erase local `rules_md`.
            legacy_remote = build_envelope(
                {
                    "preferences": {"exists": False, "content": "", "sha256": "", "updatedAtMs": 0},
                    "instances": [
                        {
                            "name": "alpha", "role": "lead", "scope": "后端与网关",
                            "repos": [], "keywords": [], "header": "", "key_decisions": [],
                            "updated_at_text": "2026-12-25 18:00",
                            "created_at_ms": 2000, "updated_at_ms": 9000,
                        }
                    ],
                    "tasks": [], "decisions": [], "inbox": [], "tombstones": [],
                },
                source_host_id="host-legacy",
                exported_at_ms=9000,
            )
            local_snap = export_snapshot(conn_b, self.home_b, now_ms_val=9500)
            plan = merge_snapshots(
                {
                    "instances": [inst_b], "tasks": [], "decisions": [],
                    "inbox": [], "tombstones": [], "preferences": local_snap["payload"]["preferences"],
                },
                legacy_remote["payload"],
                base_preferences_sha256=None,
                home=self.home_b,
                now_ms_val=9500,
            )
            self.assertEqual(plan["instances"]["alpha"]["scope"], "后端与网关")
            self.assertEqual(plan["instances"]["alpha"]["rules_md"], "专注 API 兼容审查")

            # Also verify via apply_remote_snapshot end-to-end: legacy remote updates scope without erasing rules_md.
            apply_remote_snapshot(conn_b, self.home_b, legacy_remote, now_ms_val=9600)
            inst_after_legacy = core.get_instance(conn_b, "alpha")
            assert inst_after_legacy is not None
            self.assertEqual(inst_after_legacy["scope"], "后端与网关")
            self.assertEqual(inst_after_legacy["rules_md"], "专注 API 兼容审查")

            # Newer v3 remote explicitly clearing `rules_md: ""` DOES clear local `rules_md`.
            clear_remote = build_envelope(
                {
                    "preferences": {"exists": False, "content": "", "sha256": "", "updatedAtMs": 0},
                    "instances": [
                        {
                            "name": "alpha", "role": "lead", "scope": "后端与网关",
                            "repos": [], "keywords": [], "header": "", "key_decisions": [],
                            "rules_md": "",
                            "updated_at_text": "2026-12-25 18:05",
                            "created_at_ms": 2000, "updated_at_ms": 12000,
                        }
                    ],
                    "tasks": [], "decisions": [], "inbox": [], "tombstones": [],
                },
                source_host_id="host-v3",
                exported_at_ms=12000,
            )
            apply_remote_snapshot(conn_b, self.home_b, clear_remote, now_ms_val=12100)
            inst_cleared = core.get_instance(conn_b, "alpha")
            assert inst_cleared is not None
            self.assertEqual(inst_cleared["rules_md"], "")
        finally:
            conn_b.close()

    def test_staged_dev_lead_local_md_blocked_by_check_standards(self) -> None:
        repo = self.root / "staged-repo"
        repo.mkdir()
        _git(repo, "init", "-b", "dev")
        (repo / ".dev-lead.local.md").write_text("# Private local repo rule\n", encoding="utf-8")
        _git(repo, "add", "-f", ".dev-lead.local.md")
        proc = subprocess.run(
            [sys.executable, str(CHECKER_PATH), "--repo-root", str(repo), "--staged"],
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(".dev-lead.local.md", proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
