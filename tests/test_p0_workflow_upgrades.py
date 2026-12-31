"""Tests for T36 P0 workflow upgrades & Context Bill diagnostics:
1. Slimmed SKILL.md (<=100 lines, <=10KB, <=4500 tokens), SSOT sync, and 4 on-demand references/*.md.
2. Dedicated devlead_worker.md, upgraded devlead_reviewer.md (evidence-backed blockers, APPROVE_WITH_NITS, 1-2 round cap), and Claude agent symlinking.
3. runtime/context_bill.py unit tests (normal, missing files, warn threshold, on-demand exclusion) & `doctor` CLI e2e.
4. Zero-instance conversational setup-guide pointer in hooks/messages.py without polluting existing instances.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import core  # noqa: E402
from core.context_builder import estimate_tokens  # noqa: E402
from hooks import messages as hm  # noqa: E402
from plugins.harnesses import NormalizedEvent, detect_plugin  # noqa: E402
from plugins.harnesses.mcp_config import install_claude_agents, uninstall_claude_agents  # noqa: E402
from runtime.context_bill import MAX_MEASURE_BYTES, SKILL_MD_BUDGET_TOKENS, _measure_file, build_context_bill  # noqa: E402

SKILL_DIR = REPO_ROOT / "skills" / "dev-lead"
SKILL_MD = SKILL_DIR / "SKILL.md"
REFS_DIR = SKILL_DIR / "references"
AGENTS_DIR = REPO_ROOT / "plugins" / "dev-lead-panel" / "agents"
CLI_PY = REPO_ROOT / "core" / "cli.py"

EXPECTED_REFERENCES: tuple[str, ...] = (
    "setup-guide.md",
    "worker-rules.md",
    "review-and-routing.md",
    "advanced-ops.md",
)

BANNED_CLICHE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"不是[^，。\n]{1,24}而是"),
    re.compile(r"不只是[^，。\n]{1,24}更是"),
    re.compile(r"不再是[^，。\n]{1,24}而是"),
    re.compile(r"与其说[^，。\n]{1,24}不如说"),
    re.compile(r"不仅是[^，。\n]{1,24}更是"),
    re.compile(r"止血阀"),
)


def _assert_no_cliches(tc: unittest.TestCase, text: str, label: str) -> None:
    for pat in BANNED_CLICHE_PATTERNS:
        m = pat.search(text)
        tc.assertIsNone(m, f"{label} contains banned phrase: {m.group(0) if m else ''!r}")


def _parse_frontmatter(path: Path) -> tuple[dict[str, Any], str]:
    text = path.read_text(encoding="utf-8")
    match = re.match(r"^---\n(.*?)\n---\n(.*)$", text, re.DOTALL)
    assert match is not None, f"Missing YAML frontmatter in {path}"
    fm_raw, body = match.group(1), match.group(2)
    parsed: dict[str, Any] = {}
    current_list_key: str | None = None
    for line in fm_raw.splitlines():
        if not line.strip():
            continue
        if line.startswith("  - ") and current_list_key:
            parsed.setdefault(current_list_key, []).append(line[4:].strip())
            continue
        current_list_key = None
        k, sep, v = line.partition(":")
        assert sep, f"Malformed frontmatter line in {path}: {line!r}"
        key, val = k.strip(), v.strip()
        if not val:
            parsed[key] = []
            current_list_key = key
        else:
            parsed[key] = val.strip('"')
    return parsed, body


class SkillSlimAndReferencesTest(unittest.TestCase):
    def test_skill_md_budget_and_references_index(self) -> None:
        raw = SKILL_MD.read_bytes()
        text = raw.decode("utf-8")
        lines = text.splitlines()
        tokens = estimate_tokens(text)

        self.assertLessEqual(len(lines), 100, f"SKILL.md too long: {len(lines)} lines")
        self.assertLessEqual(len(raw), 10_240, f"SKILL.md too large: {len(raw)} bytes")
        self.assertLessEqual(tokens, 3800, f"SKILL.md token estimate too high: {tokens}")
        self.assertLessEqual(tokens, SKILL_MD_BUDGET_TOKENS)
        _assert_no_cliches(self, text, "skills/dev-lead/SKILL.md")

        for ref_name in EXPECTED_REFERENCES:
            ref_path = REFS_DIR / ref_name
            self.assertTrue(ref_path.is_file(), f"Missing reference card: {ref_path}")
            ref_text = ref_path.read_text(encoding="utf-8")
            ref_lines = ref_text.splitlines()
            self.assertGreater(len(ref_lines), 10)
            self.assertLessEqual(len(ref_lines), 150, f"{ref_name} exceeds 150 lines ({len(ref_lines)})")
            self.assertIn(f"references/{ref_name}", text, f"SKILL.md missing index entry for {ref_name}")
            _assert_no_cliches(self, ref_text, f"skills/dev-lead/references/{ref_name}")


class SubagentContractsTest(unittest.TestCase):
    def test_devlead_worker_and_upgraded_reviewer_contracts(self) -> None:
        worker_path = AGENTS_DIR / "devlead_worker.md"
        reviewer_path = AGENTS_DIR / "devlead_reviewer.md"
        self.assertTrue(worker_path.is_file())
        self.assertTrue(reviewer_path.is_file())

        w_fm, w_body = _parse_frontmatter(worker_path)
        self.assertEqual(w_fm["name"], "devlead_worker")
        self.assertEqual(w_fm["subagent"], "true")
        self.assertIn("replace_file_content", w_fm["tools"])
        self.assertIn("run_command", w_fm["tools"])
        self.assertIn("send_message", w_fm["tools"])
        for token in ("WHERE", "DON'T", "改动审查三问", "reports/<id>.md", "reports/<id>.summary.md", "git commit", "RUNTIME_VERIFIED"):
            self.assertIn(token, w_body)
        _assert_no_cliches(self, w_body, "devlead_worker.md")

        r_fm, r_body = _parse_frontmatter(reviewer_path)
        self.assertEqual(r_fm["name"], "devlead_reviewer")
        self.assertEqual(r_fm["subagent"], "true")
        self.assertNotIn("replace_file_content", r_fm["tools"])
        for token in (
            "实证 Blocker 铁律",
            "APPROVE_WITH_NITS",
            "CHANGES_REQUESTED",
            "P3 Nit",
            "2 rounds",
            "P#",
            "WHERE",
            "DON'T",
            "改动审查三问",
            "RUNTIME_VERIFIED",
        ):
            self.assertIn(token, r_body)
        self.assertIn("heterogeneous model", r_body.lower())
        _assert_no_cliches(self, r_body, "devlead_reviewer.md")

    def test_claude_agents_install_includes_devlead_worker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            agents_dir = fake_home / ".claude" / "agents"
            agents_dir.mkdir(parents=True, exist_ok=True)
            keep_file = agents_dir / "CustomUserAgent.md"
            keep_file.write_text("# user agent\n", encoding="utf-8")

            prev_override = os.environ.pop("CLAUDE_CONFIG_DIR", None)
            try:
                installed = install_claude_agents(REPO_ROOT, fake_home)
                installed_names = {p.name for p in installed}
                self.assertIn("devlead_worker.md", installed_names)
                self.assertIn("devlead_reviewer.md", installed_names)
                self.assertIn("devlead_scout.md", installed_names)
                self.assertTrue((agents_dir / "devlead_worker.md").exists())

                removed = uninstall_claude_agents(fake_home)
                removed_names = {p.name for p in removed}
                self.assertIn("devlead_worker.md", removed_names)
                self.assertFalse((agents_dir / "devlead_worker.md").exists())
                self.assertTrue(keep_file.is_file())
            finally:
                if prev_override is not None:
                    os.environ["CLAUDE_CONFIG_DIR"] = prev_override


class ContextBillAndDoctorTest(unittest.TestCase):
    def test_build_context_bill_normal_and_on_demand_exclusion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "dl-home"
            home.mkdir(parents=True, exist_ok=True)
            (home / "preferences.md").write_text("# Prefs\n- 回复风格：cat-latex\n", encoding="utf-8")
            (home / "local.md").write_text("# Local\n- 受保护设备：phone-01\n", encoding="utf-8")

            bill = build_context_bill(home, repo_root=REPO_ROOT)
            self.assertEqual(bill["status"], "ok")
            self.assertEqual(bill["estimator"], "core.context_builder.estimate_tokens")
            self.assertTrue(bill["skillMd"]["exists"])
            self.assertEqual(bill["skillMd"]["status"], "ok")
            self.assertLessEqual(bill["skillMd"]["tokens"], SKILL_MD_BUDGET_TOKENS)
            self.assertEqual(bill["recoveryRules"]["source"], "skill_md_ssot")
            self.assertEqual(bill["recoveryRules"]["ruleCount"], 4)
            self.assertGreater(bill["recoveryRules"]["tokens"], 0)
            self.assertTrue(bill["globalPreferences"]["exists"])
            self.assertTrue(bill["localRules"]["exists"])
            self.assertTrue(bill["references"]["onDemand"])
            self.assertFalse(bill["references"]["countedInStartup"])
            self.assertEqual(bill["references"]["count"], 4)
            self.assertGreater(bill["references"]["totalTokens"], 0)

            expected_startup = (
                bill["skillMd"]["tokens"]
                + bill["globalPreferences"]["tokens"]
                + bill["localRules"]["tokens"]
            )
            self.assertEqual(bill["totalStartupTokens"], expected_startup)
            self.assertEqual(bill["onDemandTokens"], bill["references"]["totalTokens"])
            self.assertIn("启动账单", bill["summary"])
            self.assertIn("不计入启动", bill["summary"])

    def test_build_context_bill_missing_files_degrades_safely(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "empty-home"
            empty_skill = Path(td) / "empty-skill"
            home.mkdir(parents=True, exist_ok=True)
            empty_skill.mkdir(parents=True, exist_ok=True)

            bill = build_context_bill(home, repo_root=REPO_ROOT, skill_dir=empty_skill)
            self.assertEqual(bill["status"], "warn")
            self.assertFalse(bill["skillMd"]["exists"])
            self.assertEqual(bill["skillMd"]["status"], "missing")
            self.assertEqual(bill["skillMd"]["tokens"], 0)
            self.assertEqual(bill["globalPreferences"]["tokens"], 0)
            self.assertEqual(bill["localRules"]["tokens"], 0)
            self.assertEqual(bill["references"]["count"], 0)
            self.assertEqual(bill["totalStartupTokens"], 0)
            self.assertEqual(bill["recoveryRules"]["source"], "hook_fallback")
            self.assertEqual(bill["recoveryRules"]["ruleCount"], 4)

    def test_build_context_bill_warns_when_skill_exceeds_budget(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "dl-home"
            home.mkdir(parents=True, exist_ok=True)
            bill = build_context_bill(home, repo_root=REPO_ROOT, skill_budget_tokens=100)
            self.assertEqual(bill["status"], "warn")
            self.assertEqual(bill["skillMd"]["status"], "warn")
            self.assertTrue(bill["skillMd"]["hint"])
            self.assertIn("[WARN:", bill["summary"])

    @unittest.skipIf(os.name == "nt", "POSIX symlink boundary check")
    def test_references_skips_escaping_symlink_and_caps_oversized_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "dl-home"
            skill_dir = root / "skill"
            refs_dir = skill_dir / "references"
            refs_dir.mkdir(parents=True, exist_ok=True)
            home.mkdir(parents=True, exist_ok=True)
            (skill_dir / "SKILL.md").write_text("# skill\n", encoding="utf-8")
            (refs_dir / "valid.md").write_text("# Valid\nok\n", encoding="utf-8")

            outside = root / "outside-secret.md"
            outside.write_text("# Secret\n" + ("SECRET_CONTENT " * 200), encoding="utf-8")
            (refs_dir / "escape.md").symlink_to(outside)

            bill = build_context_bill(home, repo_root=REPO_ROOT, skill_dir=skill_dir)
            ref_names = [f["name"] for f in bill["references"]["files"]]
            self.assertEqual(ref_names, ["valid.md"])
            self.assertNotIn("escape.md", ref_names)

            big_file = root / "oversized.md"
            big_bytes = (b"a" * 2000) + (b"\n" + b"b" * 2000)
            big_file.write_bytes(big_bytes)
            stat, sampled_text = _measure_file(big_file, max_bytes=1024)
            self.assertTrue(stat["exists"])
            self.assertTrue(stat["truncated"])
            self.assertEqual(stat["bytes"], len(big_bytes))
            self.assertEqual(len(sampled_text.encode("utf-8")), 1024)
            self.assertGreater(stat["tokens"], estimate_tokens(sampled_text))
            self.assertEqual(MAX_MEASURE_BYTES, 2 * 1024 * 1024)

    def test_doctor_cli_e2e_returns_context_bill(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "dl-home"
            home.mkdir(parents=True, exist_ok=True)
            proc = subprocess.run(
                [sys.executable, str(CLI_PY), "--home", str(home), "doctor"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
                timeout=20,
            )
            data = json.loads(proc.stdout)
            self.assertTrue(data["ok"])
            self.assertTrue(data["healthy"])
            self.assertIn("contextBill", data)
            cb = data["contextBill"]
            self.assertEqual(cb["status"], "ok")
            self.assertTrue(cb["references"]["onDemand"])
            self.assertFalse(cb["references"]["countedInStartup"])
            self.assertGreater(cb["totalStartupTokens"], 0)
            self.assertIn("启动账单", data["summary"])


class ZeroInstanceSetupGuideHookTest(unittest.TestCase):
    def test_picker_points_to_setup_guide_only_when_zero_instances(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "dl-home"
            home.mkdir(parents=True, exist_ok=True)
            conn = core.open_db(home)
            try:
                ev = NormalizedEvent(
                    kind="pre_turn",
                    harness="antigravity",
                    raw_event_name="PreInvocation",
                    session_id="conv-zero-inst-1",
                    user_input="/dev-lead",
                    cwd=str(Path(td) / "other-workspace"),
                )
                expected_setup_abs = (REPO_ROOT / "skills" / "dev-lead" / "references" / "setup-guide.md").as_posix()
                msg_empty = hm.build_picker_message(conn, home, ev)
                self.assertIn(f"`{expected_setup_abs}`", msg_empty)
                self.assertTrue(Path(expected_setup_abs).is_file())
                self.assertIn("1 屏默认确认单", msg_empty)

                core.upsert_instance(conn, home, "alpha", scope="Core work", workspace=str(REPO_ROOT))
                msg_existing = hm.build_picker_message(conn, home, ev)
                self.assertNotIn("setup-guide.md", msg_existing)
                self.assertIn("alpha", msg_existing)

                plugin = detect_plugin(None, cli_hint="antigravity", home=home)
                prefs_path, prefs_text, _ = hm.ensure_prefs(home)
                rec_msg = hm.build_recovery_message(
                    conn,
                    home,
                    plugin,
                    ev,
                    "alpha",
                    reason="reattach",
                    created=False,
                    health={"needsAttention": False, "tasks": []},
                    needs_rename=False,
                    prefs_path=prefs_path,
                    prefs_text=prefs_text,
                    recovery_rules=hm.load_recovery_rules([], skill_path=SKILL_MD),
                )
                self.assertNotIn("setup-guide.md", rec_msg)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
