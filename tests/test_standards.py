"""Unit and integration tests for scripts/check-standards.py and .githooks."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CHECKER_PATH = REPO_ROOT / "scripts" / "check-standards.py"
PRE_COMMIT_HOOK = REPO_ROOT / ".githooks" / "pre-commit"
COMMIT_MSG_HOOK = REPO_ROOT / ".githooks" / "commit-msg"
PRE_PUSH_HOOK = REPO_ROOT / ".githooks" / "pre-push"
PLUGIN_JSON_PATH = REPO_ROOT / "plugins" / "dev-lead-panel" / "plugin.json"


def _live_release_tag() -> str:
    data = json.loads(PLUGIN_JSON_PATH.read_text(encoding="utf-8"))
    return f"v{str(data['version']).strip()}"


def _load_checker_module():
    spec = importlib.util.spec_from_file_location("check_standards", CHECKER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _write_version_fixture(
    root: Path,
    *,
    plugin_ver: str = "0.0.1",
    package_ver: str = "0.0.1",
    server_ver: str | None = "0.0.1",
    kernel_ver: str | None = None,
    include_core_dir: bool = False,
) -> None:
    plugin_dir = root / "plugins" / "dev-lead-panel"
    panel_dir = plugin_dir / "sidecars" / "panel"
    panel_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.json").write_text(
        json.dumps({"name": "dev-lead-panel", "version": plugin_ver}, indent=2) + "\n",
        encoding="utf-8",
    )
    (panel_dir / "package.json").write_text(
        json.dumps({"name": "dev-lead-panel-sidecar", "version": package_ver}, indent=2)
        + "\n",
        encoding="utf-8",
    )
    if server_ver is not None:
        (panel_dir / "server.mjs").write_text(
            f"const SERVICE_VERSION = '{server_ver}';\nexport {{ SERVICE_VERSION }};\n",
            encoding="utf-8",
        )
    else:
        (panel_dir / "server.mjs").write_text(
            "// missing SERVICE_VERSION\n",
            encoding="utf-8",
        )
    if kernel_ver is not None or include_core_dir:
        core_dir = root / "core"
        core_dir.mkdir(parents=True, exist_ok=True)
        if kernel_ver is not None:
            (core_dir / "utils.py").write_text(f'KERNEL_VERSION = "{kernel_ver}"\n', encoding="utf-8")
        else:
            (core_dir / "utils.py").write_text("# missing KERNEL_VERSION\n", encoding="utf-8")


def _write_ssot_fixture(
    root: Path,
    *,
    skill_rules: list[str] | None,
    hook_rules: list[str] | None,
    include_markers: bool = True,
) -> None:
    skill_dir = root / "skills" / "dev-lead"
    hook_dir = root / "hooks"
    skill_dir.mkdir(parents=True, exist_ok=True)
    hook_dir.mkdir(parents=True, exist_ok=True)

    if include_markers and skill_rules is not None:
        body = "\n".join(skill_rules)
        skill_text = (
            "# dev-lead\n"
            "<!-- dev-lead:recovery-rules:start -->\n"
            f"{body}\n"
            "<!-- dev-lead:recovery-rules:end -->\n"
        )
    else:
        skill_text = "# dev-lead without markers\n"
    (skill_dir / "SKILL.md").write_text(skill_text, encoding="utf-8")

    if hook_rules is not None:
        hook_text = f"FALLBACK_RECOVERY_RULES: list[str] = {hook_rules!r}\n"
    else:
        hook_text = "# missing fallback rules\n"
    (hook_dir / "dev-lead-hook.py").write_text(hook_text, encoding="utf-8")


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "Dev Lead Test")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@dev-lead.local")
    env.setdefault("GIT_COMMITTER_NAME", "Dev Lead Test")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@dev-lead.local")
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )


class TestCommitValidation(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_checker_module()

    def test_valid_conventional_commits(self) -> None:
        valid_subjects = [
            "feat: initialize repository layout",
            "feat(panel): add decision letter quick look preview",
            "fix(hook): prevent stale window double write",
            "refactor(panel,install): extract sidecar domain layers",
            "perf(registry): cache parsed role card index",
            "ui(panel): tune dark theme contrast tokens",
            "polish(panel,install): refine narrow-pane UI and favicon",
            "docs(standards): add contributing guide and hooks",
            "test(standards): cover commit and branch validators",
            "chore(ci): keep shell script syntax checks synced",
            "ci: enforce PR branch and commit standards",
            "build(install): support --link-plugin flag",
            "revert(panel): roll back experimental popover animation",
            "feat(hook)!: switch hook payload schema to v2",
            "feat(ci): update standards check workflow",
            "test(standards): test placeholder rejection logic",
            "docs: 补充协作规范与本地钩子说明",
        ]
        for subject in valid_subjects:
            with self.subTest(subject=subject):
                res = self.mod.validate_commit_message(subject)
                self.assertTrue(res.ok, f"Expected valid, got errors: {res.errors}")

    def test_merge_and_revert_commits_are_auto_allowed(self) -> None:
        special_subjects = [
            "Merge pull request #42 from rayyyduan/feat/multi-harness",
            "Merge branch 'feat/standards' into dev",
            "Merge remote-tracking branch 'origin/main'",
            'Revert "feat(panel): implement Decision Letter + Triage Queue sidecar panel"',
            'Revert "polish(panel,install): ' + "x" * 95 + '"',
        ]
        for subject in special_subjects:
            with self.subTest(subject=subject):
                res = self.mod.validate_commit_message(subject)
                self.assertTrue(res.ok, f"Expected auto-allow, got errors: {res.errors}")

    def test_length_soft_warning_and_hard_limit(self) -> None:
        prefix = "feat(panel): "
        len_72 = prefix + "a" * (72 - len(prefix))
        len_85 = prefix + "a" * (85 - len(prefix))
        len_100 = prefix + "a" * (100 - len(prefix))
        len_101 = prefix + "a" * (101 - len(prefix))

        res_72 = self.mod.validate_commit_message(len_72)
        self.assertTrue(res_72.ok)
        self.assertEqual(res_72.warnings, [])

        res_85 = self.mod.validate_commit_message(len_85)
        self.assertTrue(res_85.ok)
        self.assertEqual(len(res_85.warnings), 1)

        res_100 = self.mod.validate_commit_message(len_100)
        self.assertTrue(res_100.ok)
        self.assertEqual(len(res_100.warnings), 1)

        res_101 = self.mod.validate_commit_message(len_101)
        self.assertFalse(res_101.ok)
        self.assertTrue(any("100 chars" in err for err in res_101.errors))

    def test_invalid_commit_messages_are_rejected(self) -> None:
        invalid_cases = [
            ("", "empty"),
            ("   \n\n  ", "empty"),
            ("plain message without type", "Conventional Commits"),
            ("feature(panel): unsupported type", "invalid commit type"),
            ("Feat(panel): uppercase type", "invalid commit type"),
            ("feat(): empty scope", "invalid commit scope"),
            ("feat(Panel): uppercase scope", "invalid commit scope"),
            ("feat(panel, install): space in scope", "invalid commit scope"),
            ("feat(panel):no space after colon", "one space"),
            ("feat(panel):  double space after colon", "one space"),
            ("feat(panel): trailing period.", "trailing period"),
            ("feat(panel): 中文句末句号。", "trailing period"),
            ("chore: wip", "placeholder"),
            ("chore: WIP 2", "placeholder"),
            ("chore: tmp", "placeholder"),
            ("test: test", "placeholder"),
            ("chore: update", "placeholder"),
            ("fix: fix bug", "placeholder"),
            ("chore: misc", "placeholder"),
            ("chore: 更新", "placeholder"),
            ("fix: a", "placeholder"),
            ("Merge", "Conventional Commits"),
            ('Revert ""', "Conventional Commits"),
        ]
        for subject, expected_hint in invalid_cases:
            with self.subTest(subject=subject):
                res = self.mod.validate_commit_message(subject)
                self.assertFalse(res.ok, f"Expected invalid for {subject!r}")
                joined = " | ".join(res.errors).lower()
                self.assertIn(expected_hint.lower(), joined)

    def test_commit_file_strips_comments_and_scissor_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            msg_file = Path(tmp) / "COMMIT_EDITMSG"
            msg_file.write_text(
                "\n# leading comment\n"
                "fix(panel): anchor narrow popover inside viewport\n\n"
                "Body paragraph explaining the layout fix.\n"
                "# Please enter the commit message.\n"
                "# ------------------------ >8 ------------------------\n"
                "diff --git a/foo b/foo\n"
                "not a conventional commit line\n",
                encoding="utf-8",
            )
            res = self.mod.validate_commit_file(msg_file)
            self.assertTrue(res.ok, res.errors)

            empty_comments = Path(tmp) / "EMPTY_EDITMSG"
            empty_comments.write_text(
                "# Only comments\n# ------------------------ >8 ------------------------\n"
                "diff --git a/a b/a\n",
                encoding="utf-8",
            )
            res_empty = self.mod.validate_commit_file(empty_comments)
            self.assertFalse(res_empty.ok)


class TestBranchValidation(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_checker_module()

    def test_valid_branch_names_including_dev(self) -> None:
        valid_branches = [
            "main",
            "master",
            "dev",
            "gh-pages",
            "HEAD",
            "feat/multi-harness",
            "fix/narrow-popover",
            "refactor/sidecar-layers",
            "perf/fast-transcript-scan",
            "ui/theme_sync",
            "polish/quick-look",
            "docs/standards",
            "test/standards-suite",
            "chore/ci",
            "ci/pr-checks",
            "build/installer-symlinks",
            "release/v0.4.0",
            "feat/" + "a" * 63,
        ]
        for name in valid_branches:
            with self.subTest(branch=name):
                res = self.mod.validate_branch_name(name)
                self.assertTrue(res.ok, res.errors)

    def test_invalid_branch_names(self) -> None:
        invalid_branches = [
            "",
            "   ",
            "develop",
            "feature/multi-harness",
            "Feat/multi-harness",
            "feat/Multi-Harness",
            "feat/a",
            "feat/",
            "feat/-leading-dash",
            "feat/nested/topic",
            "feat/bad..topic",
            "feat/" + "a" * 64,
            "my-quick-fix",
        ]
        for name in invalid_branches:
            with self.subTest(branch=name):
                res = self.mod.validate_branch_name(name)
                self.assertFalse(res.ok, f"Expected invalid branch: {name!r}")


class TestVersionsTagAndSSOT(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_checker_module()

    def test_versions_consistent_and_drift_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_version_fixture(root, plugin_ver="0.4.0", package_ver="0.4.0", server_ver="0.4.0")
            res_ok = self.mod.check_versions(root)
            self.assertTrue(res_ok.ok, res_ok.errors)
            self.assertIn("0.4.0", res_ok.detail)

            # Drift in server.mjs
            _write_version_fixture(root, plugin_ver="0.4.0", package_ver="0.4.0", server_ver="0.3.9")
            res_drift = self.mod.check_versions(root)
            self.assertFalse(res_drift.ok)
            self.assertTrue(any("version mismatch" in e for e in res_drift.errors))

            # Missing SERVICE_VERSION
            _write_version_fixture(root, plugin_ver="0.4.0", package_ver="0.4.0", server_ver=None)
            res_missing = self.mod.check_versions(root)
            self.assertFalse(res_missing.ok)
            self.assertTrue(any("SERVICE_VERSION" in e for e in res_missing.errors))

            # Invalid semver
            _write_version_fixture(root, plugin_ver="v0.4", package_ver="v0.4", server_ver="v0.4")
            res_bad = self.mod.check_versions(root)
            self.assertFalse(res_bad.ok)
            self.assertTrue(any("invalid semver" in e for e in res_bad.errors))

            # 4-way sync with core/utils.py KERNEL_VERSION and plugin minKernelVersion check
            _write_version_fixture(root, plugin_ver="0.0.1", package_ver="0.0.1", server_ver="0.0.1", kernel_ver="0.0.1")
            p_dir = root / "plugins" / "builtin" / "sample"
            p_dir.mkdir(parents=True, exist_ok=True)
            (p_dir / "dev-lead-plugin.json").write_text(
                json.dumps({"id": "builtin.sample", "compatibility": {"minKernelVersion": "0.0.1"}}) + "\n",
                encoding="utf-8",
            )
            res_four = self.mod.check_versions(root)
            self.assertTrue(res_four.ok, res_four.errors)
            self.assertIn("core/utils.py", res_four.detail)

            # KERNEL_VERSION drift rejected
            _write_version_fixture(root, plugin_ver="0.0.1", package_ver="0.0.1", server_ver="0.0.1", kernel_ver="0.0.2")
            res_k_drift = self.mod.check_versions(root)
            self.assertFalse(res_k_drift.ok)
            self.assertTrue(any("version mismatch" in e for e in res_k_drift.errors))

            # Missing KERNEL_VERSION constant rejected
            _write_version_fixture(root, plugin_ver="0.0.1", package_ver="0.0.1", server_ver="0.0.1", kernel_ver=None, include_core_dir=True)
            res_k_missing = self.mod.check_versions(root)
            self.assertFalse(res_k_missing.ok)
            self.assertTrue(any("KERNEL_VERSION" in e for e in res_k_missing.errors))

            # Plugin minKernelVersion > KERNEL_VERSION rejected
            _write_version_fixture(root, plugin_ver="0.0.1", package_ver="0.0.1", server_ver="0.0.1", kernel_ver="0.0.1")
            (p_dir / "dev-lead-plugin.json").write_text(
                json.dumps({"id": "builtin.sample", "compatibility": {"minKernelVersion": "0.5.0"}}) + "\n",
                encoding="utf-8",
            )
            res_min_k = self.mod.check_versions(root)
            self.assertFalse(res_min_k.ok)
            self.assertTrue(any("minKernelVersion" in e for e in res_min_k.errors))

    def test_tag_validation_matches_and_rejects_mismatches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_version_fixture(root, plugin_ver="0.4.0", package_ver="0.4.0", server_ver="0.4.0")

            res_ok = self.mod.check_tag("v0.4.0", root)
            self.assertTrue(res_ok.ok, res_ok.errors)

            res_mismatch = self.mod.check_tag("v0.4.1", root)
            self.assertFalse(res_mismatch.ok)
            self.assertTrue(any("expects version '0.4.1'" in e for e in res_mismatch.errors))

            for bad_tag in ("", "0.4.0", "v0.4", "release-0.4.0", "v0.4.0.1"):
                with self.subTest(bad_tag=bad_tag):
                    res_bad = self.mod.check_tag(bad_tag, root)
                    self.assertFalse(res_bad.ok)
                    self.assertTrue(any("invalid release tag" in e for e in res_bad.errors))

            # Prerelease SemVer tag matches matching prerelease manifests
            _write_version_fixture(
                root,
                plugin_ver="0.5.0-rc.1",
                package_ver="0.5.0-rc.1",
                server_ver="0.5.0-rc.1",
            )
            res_pre = self.mod.check_tag("v0.5.0-rc.1", root)
            self.assertTrue(res_pre.ok, res_pre.errors)

            # Drifted manifest fails tag check even if tag matches plugin.json
            _write_version_fixture(root, plugin_ver="0.4.0", package_ver="0.4.0", server_ver="0.3.9")
            res_drift = self.mod.check_tag("v0.4.0", root)
            self.assertFalse(res_drift.ok)
            self.assertTrue(any("version mismatch" in e for e in res_drift.errors))

    def test_ssot_synced_and_drift_detection(self) -> None:
        rules = ["2. Rule two.", "3. Rule three."]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_ssot_fixture(root, skill_rules=rules, hook_rules=rules)
            res_ok = self.mod.check_ssot(root)
            self.assertTrue(res_ok.ok, res_ok.errors)

            # Content drift
            _write_ssot_fixture(root, skill_rules=rules, hook_rules=["2. Rule two.", "3. Rule drifted."])
            res_drift = self.mod.check_ssot(root)
            self.assertFalse(res_drift.ok)
            self.assertTrue(any("drift" in e for e in res_drift.errors))

            # Missing SKILL.md markers
            _write_ssot_fixture(root, skill_rules=rules, hook_rules=rules, include_markers=False)
            res_no_markers = self.mod.check_ssot(root)
            self.assertFalse(res_no_markers.ok)
            self.assertTrue(any("missing SSOT markers" in e for e in res_no_markers.errors))

            # Missing FALLBACK_RECOVERY_RULES
            _write_ssot_fixture(root, skill_rules=rules, hook_rules=None)
            res_no_fallback = self.mod.check_ssot(root)
            self.assertFalse(res_no_fallback.ok)
            self.assertTrue(any("FALLBACK_RECOVERY_RULES" in e for e in res_no_fallback.errors))

    def test_live_repository_passes_versions_tag_ssot_and_git_history(self) -> None:
        res_ver = self.mod.check_versions(REPO_ROOT)
        self.assertTrue(res_ver.ok, res_ver.errors)

        res_tag = self.mod.check_tag(_live_release_tag(), REPO_ROOT)
        self.assertTrue(res_tag.ok, res_tag.errors)

        res_ssot = self.mod.check_ssot(REPO_ROOT)
        self.assertTrue(res_ssot.ok, res_ssot.errors)

        res_history = self.mod.validate_commit_range("HEAD", REPO_ROOT)
        self.assertTrue(res_history.ok, res_history.errors)


class TestStagedHygiene(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_checker_module()

    def test_staged_files_accepts_clean_files_and_valid_lf_shell(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "scripts").mkdir()
            (root / ".githooks").mkdir()
            (root / "README.md").write_text("# clean\n", encoding="utf-8")
            (root / ".env.example").write_text("DEV_LEAD_HOME=~/.local/share/dev-lead\n", encoding="utf-8")
            (root / "scripts" / "ok.sh").write_bytes(b"#!/usr/bin/env bash\necho ok\n")
            (root / ".githooks" / "sample-hook").write_bytes(b"#!/usr/bin/env bash\nset -euo pipefail\n")

            res = self.mod.check_staged_files(
                root,
                explicit_files=[
                    "README.md",
                    ".env.example",
                    "scripts/ok.sh",
                    ".githooks/sample-hook",
                ],
            )
            self.assertTrue(res.ok, res.errors)
            self.assertIn("2 shell script(s)", res.detail)

    def test_staged_files_blocks_sensitive_and_runtime_files(self) -> None:
        forbidden_paths = [
            ".owner",
            "instances/alpha/.owner.json",
            ".env",
            ".env.local",
            "certs/server.pem",
            "secrets/signing.key",
            ".pending-ack.json",
            "wecom-bridge.json",
            "nested/.DS_Store",
            "keys/id_ed25519",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in forbidden_paths:
                with self.subTest(rel=rel):
                    p = root / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text("dummy\n", encoding="utf-8")
                    res = self.mod.check_staged_files(root, explicit_files=[rel])
                    self.assertFalse(res.ok, f"Expected forbidden file {rel!r} to fail")
                    self.assertTrue(any("forbidden" in e.lower() for e in res.errors))

    def test_staged_files_blocks_oversized_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            big_file = root / "assets" / "dump.bin"
            big_file.parent.mkdir(parents=True)
            big_file.write_bytes(b"x" * (1024 * 1024 + 1))

            res = self.mod.check_staged_files(root, explicit_files=["assets/dump.bin"])
            self.assertFalse(res.ok)
            self.assertTrue(any("exceeds" in e for e in res.errors))

    def test_staged_files_blocks_shell_crlf_and_syntax_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "scripts").mkdir()
            (root / ".githooks").mkdir()

            crlf_sh = root / "scripts" / "crlf.sh"
            crlf_sh.write_bytes(b"#!/usr/bin/env bash\r\necho hi\r\n")
            res_crlf = self.mod.check_staged_files(root, explicit_files=["scripts/crlf.sh"])
            self.assertFalse(res_crlf.ok)
            self.assertTrue(any("CRLF" in e for e in res_crlf.errors))

            crlf_hook = root / ".githooks" / "custom"
            crlf_hook.write_bytes(b"#!/usr/bin/env bash\r\necho hi\r\n")
            res_hook_crlf = self.mod.check_staged_files(root, explicit_files=[".githooks/custom"])
            self.assertFalse(res_hook_crlf.ok)
            self.assertTrue(any("CRLF" in e for e in res_hook_crlf.errors))

            broken_sh = root / "scripts" / "broken.sh"
            broken_sh.write_bytes(b"#!/usr/bin/env bash\nif true; then\n  echo oops\n")
            res_syntax = self.mod.check_staged_files(root, explicit_files=["scripts/broken.sh"])
            self.assertFalse(res_syntax.ok)
            self.assertTrue(any("bash -n" in e for e in res_syntax.errors))

    def test_git_staged_index_check_and_pre_commit_hook(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init", "-b", "dev")
            _git(repo, "config", "core.autocrlf", "false")
            (repo / "scripts").mkdir()
            (repo / "scripts" / "clean.sh").write_bytes(b"#!/usr/bin/env bash\necho clean\n")
            _git(repo, "add", "scripts/clean.sh")

            # Clean staged index passes
            res_ok = self.mod.check_staged_files(repo, explicit_files=None)
            self.assertTrue(res_ok.ok, res_ok.errors)

            # Stage a sensitive file -> blocked via CLI --staged
            (repo / ".owner.json").write_text('{"pid": 1}\n', encoding="utf-8")
            _git(repo, "add", ".owner.json")
            proc_bad = subprocess.run(
                [sys.executable, str(CHECKER_PATH), "--repo-root", str(repo), "--staged"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_bad.returncode, 1)
            self.assertIn(".owner.json", proc_bad.stderr)

            # Unstage .owner.json and stage a CRLF shell script -> blocked even if working copy fixed later
            _git(repo, "reset", "HEAD", "--", ".owner.json")
            (repo / "scripts" / "bad.sh").write_bytes(b"#!/usr/bin/env bash\r\necho crlf\r\n")
            _git(repo, "add", "scripts/bad.sh")
            (repo / "scripts" / "bad.sh").write_bytes(b"#!/usr/bin/env bash\necho lf_only_in_worktree\n")

            proc_crlf = subprocess.run(
                [sys.executable, str(CHECKER_PATH), "--repo-root", str(repo), "--staged"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_crlf.returncode, 1)
            self.assertIn("CRLF", proc_crlf.stderr)


class TestCommitRangeAndCLIAndHooks(unittest.TestCase):
    def test_commit_range_detects_bad_commit_in_temp_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init", "-b", "dev")
            (repo / "a.txt").write_text("one\n", encoding="utf-8")
            _git(repo, "add", "a.txt")
            _git(repo, "commit", "-m", "feat(core): initial commit")
            base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

            (repo / "a.txt").write_text("two\n", encoding="utf-8")
            _git(repo, "add", "a.txt")
            _git(repo, "commit", "-m", "fix(core): handle empty state")
            good_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

            ok_proc = subprocess.run(
                [
                    sys.executable,
                    str(CHECKER_PATH),
                    "--repo-root",
                    str(repo),
                    "--commit-range",
                    f"{base_sha}..{good_sha}",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)

            (repo / "a.txt").write_text("three\n", encoding="utf-8")
            _git(repo, "add", "a.txt")
            _git(repo, "commit", "-m", "chore: wip")
            bad_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

            bad_proc = subprocess.run(
                [
                    sys.executable,
                    str(CHECKER_PATH),
                    "--repo-root",
                    str(repo),
                    "--commit-range",
                    f"{base_sha}..{bad_sha}",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(bad_proc.returncode, 1)
            self.assertIn(bad_sha[:8], bad_proc.stderr)

    def test_cli_flags_all_tag_and_staged_files_on_live_repo(self) -> None:
        live_tag = _live_release_tag()
        proc_all = subprocess.run(
            [sys.executable, str(CHECKER_PATH), "--all", "--tag", live_tag],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_all.returncode, 0, proc_all.stderr)
        self.assertIn("[PASS] versions", proc_all.stdout)
        self.assertIn(f"[PASS] tag ({live_tag})", proc_all.stdout)
        self.assertIn("[PASS] ssot", proc_all.stdout)
        self.assertIn("[PASS] file-size", proc_all.stdout)
        self.assertIn("[PASS] layer-deps", proc_all.stdout)
        self.assertIn("[PASS] core-terms", proc_all.stdout)

        proc_staged_explicit = subprocess.run(
            [
                sys.executable,
                str(CHECKER_PATH),
                "--staged-files",
                "install.sh",
                ".githooks/pre-commit",
                ".githooks/commit-msg",
                ".githooks/pre-push",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_staged_explicit.returncode, 0, proc_staged_explicit.stderr)
        self.assertIn("4 shell script(s)", proc_staged_explicit.stdout)

        proc_no_args = subprocess.run(
            [sys.executable, str(CHECKER_PATH)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_no_args.returncode, 2)

        proc_bad_text = subprocess.run(
            [sys.executable, str(CHECKER_PATH), "--commit-text", "chore: update"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_bad_text.returncode, 1)

    @unittest.skipIf(os.name == "nt", "Unix .githooks bash scripts require POSIX execution")
    def test_githooks_executable_and_commit_msg_and_pre_commit_hooks(self) -> None:
        for hook_path in (CHECKER_PATH, PRE_COMMIT_HOOK, COMMIT_MSG_HOOK, PRE_PUSH_HOOK):
            self.assertTrue(hook_path.is_file(), f"Missing {hook_path}")
            mode = hook_path.stat().st_mode
            self.assertTrue(mode & stat.S_IXUSR, f"Expected executable bit on {hook_path}")

        res_pre_commit = subprocess.run(
            [str(PRE_COMMIT_HOOK)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(res_pre_commit.returncode, 0, res_pre_commit.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            good_file = Path(tmp) / "good.txt"
            good_file.write_text("docs(standards): verify commit-msg hook\n", encoding="utf-8")
            res_good = subprocess.run(
                [str(COMMIT_MSG_HOOK), str(good_file)],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(res_good.returncode, 0, res_good.stderr)

            bad_file = Path(tmp) / "bad.txt"
            bad_file.write_text("wip\n", encoding="utf-8")
            res_bad = subprocess.run(
                [str(COMMIT_MSG_HOOK), str(bad_file)],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(res_bad.returncode, 1)

    @unittest.skipIf(os.name == "nt", "Unix .githooks bash scripts require POSIX execution")
    def test_pre_push_hook_enforces_dual_track_main_and_dev_rules(self) -> None:
        head_sha = _git(REPO_ROOT, "rev-parse", "HEAD").stdout.strip()
        parent_sha = _git(REPO_ROOT, "rev-parse", "HEAD~1").stdout.strip()
        zero_sha = "0" * 40

        base_env = dict(os.environ)
        base_env.pop("DEV_LEAD_ALLOW_MAIN_PUSH", None)

        # 1. Direct push to main is blocked by default even when fast-forward
        res_main_default = subprocess.run(
            [str(PRE_PUSH_HOOK), "origin", "https://example.invalid/repo.git"],
            cwd=str(REPO_ROOT),
            env=base_env,
            input=f"refs/heads/main {head_sha} refs/heads/main {parent_sha}\n",
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_main_default.returncode, 1)
        self.assertIn("BLOCKED", res_main_default.stderr)
        self.assertIn("dev -> main", res_main_default.stderr)
        self.assertIn("DEV_LEAD_ALLOW_MAIN_PUSH=1", res_main_default.stderr)

        # 2. Fast-forward push to main is allowed with DEV_LEAD_ALLOW_MAIN_PUSH=1
        override_env = dict(base_env, DEV_LEAD_ALLOW_MAIN_PUSH="1")
        res_main_override = subprocess.run(
            [str(PRE_PUSH_HOOK), "origin", "https://example.invalid/repo.git"],
            cwd=str(REPO_ROOT),
            env=override_env,
            input=f"refs/heads/main {head_sha} refs/heads/main {parent_sha}\n",
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_main_override.returncode, 0, res_main_override.stderr)
        self.assertIn("DEV_LEAD_ALLOW_MAIN_PUSH=1", res_main_override.stderr)

        # 3. Deleting main is blocked even with DEV_LEAD_ALLOW_MAIN_PUSH=1
        res_del_main = subprocess.run(
            [str(PRE_PUSH_HOOK), "origin", "https://example.invalid/repo.git"],
            cwd=str(REPO_ROOT),
            env=override_env,
            input=f"(delete) {zero_sha} refs/heads/main {head_sha}\n",
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_del_main.returncode, 1)
        self.assertIn("BLOCKED", res_del_main.stderr)

        # 4. Non-fast-forward (force) push to main is blocked even with DEV_LEAD_ALLOW_MAIN_PUSH=1
        res_force_main = subprocess.run(
            [str(PRE_PUSH_HOOK), "origin", "https://example.invalid/repo.git"],
            cwd=str(REPO_ROOT),
            env=override_env,
            input=f"refs/heads/main {parent_sha} refs/heads/main {head_sha}\n",
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_force_main.returncode, 1)
        self.assertIn("BLOCKED", res_force_main.stderr)

        # 5. Fast-forward and initial creation push to dev are allowed
        res_dev_ff = subprocess.run(
            [str(PRE_PUSH_HOOK), "origin", "https://example.invalid/repo.git"],
            cwd=str(REPO_ROOT),
            env=base_env,
            input=f"refs/heads/dev {head_sha} refs/heads/dev {parent_sha}\n",
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_dev_ff.returncode, 0, res_dev_ff.stderr)

        res_dev_new = subprocess.run(
            [str(PRE_PUSH_HOOK), "origin", "https://example.invalid/repo.git"],
            cwd=str(REPO_ROOT),
            env=base_env,
            input=f"refs/heads/dev {head_sha} refs/heads/dev {zero_sha}\n",
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_dev_new.returncode, 0, res_dev_new.stderr)

        # 6. Deleting or force-pushing dev is blocked
        res_del_dev = subprocess.run(
            [str(PRE_PUSH_HOOK), "origin", "https://example.invalid/repo.git"],
            cwd=str(REPO_ROOT),
            env=base_env,
            input=f"(delete) {zero_sha} refs/heads/dev {head_sha}\n",
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_del_dev.returncode, 1)
        self.assertIn("BLOCKED", res_del_dev.stderr)

        res_force_dev = subprocess.run(
            [str(PRE_PUSH_HOOK), "origin", "https://example.invalid/repo.git"],
            cwd=str(REPO_ROOT),
            env=base_env,
            input=f"refs/heads/dev {parent_sha} refs/heads/dev {head_sha}\n",
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_force_dev.returncode, 1)
        self.assertIn("BLOCKED", res_force_dev.stderr)

        # 7. Pushing matching release tag passes; mismatched release tag is blocked
        live_tag = _live_release_tag()
        res_tag_ok = subprocess.run(
            [str(PRE_PUSH_HOOK), "origin", "https://example.invalid/repo.git"],
            cwd=str(REPO_ROOT),
            env=base_env,
            input=f"refs/tags/{live_tag} {head_sha} refs/tags/{live_tag} {zero_sha}\n",
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_tag_ok.returncode, 0, res_tag_ok.stderr)

        res_tag_bad = subprocess.run(
            [str(PRE_PUSH_HOOK), "origin", "https://example.invalid/repo.git"],
            cwd=str(REPO_ROOT),
            env=base_env,
            input=f"refs/tags/v9.9.9 {head_sha} refs/tags/v9.9.9 {zero_sha}\n",
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_tag_bad.returncode, 1)
        self.assertIn("expects version '9.9.9'", res_tag_bad.stderr)

        # 8. Pushing to an invalid remote branch name is rejected
        res_bad_branch = subprocess.run(
            [str(PRE_PUSH_HOOK), "origin", "https://example.invalid/repo.git"],
            cwd=str(REPO_ROOT),
            env=base_env,
            input=f"refs/heads/dev {head_sha} refs/heads/BadBranch {zero_sha}\n",
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_bad_branch.returncode, 1)
        self.assertIn("invalid branch name", res_bad_branch.stderr)


class TestFileSizeRatchet(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_checker_module()

    @staticmethod
    def _write_lines(path: Path, count: int) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x = 1\n" * count, encoding="utf-8")

    def test_legacy_line_limits_ratchet_invariants(self) -> None:
        self.assertEqual(self.mod.DEFAULT_MAX_SOURCE_LINES, 500)
        self.assertGreater(
            len(self.mod.LEGACY_LINE_LIMITS),
            0,
            "LEGACY_LINE_LIMITS should lock existing 501-950 line cohesive files behind shrink-only ceilings",
        )
        for rel_path, ceiling in self.mod.LEGACY_LINE_LIMITS.items():
            abs_path = REPO_ROOT / rel_path
            self.assertTrue(abs_path.is_file(), f"Stale LEGACY_LINE_LIMITS entry: {rel_path}")
            self.assertGreater(ceiling, self.mod.DEFAULT_MAX_SOURCE_LINES, f"{rel_path} ceiling <= 500 should be removed")
            actual = self.mod._count_file_lines(abs_path)
            self.assertLessEqual(actual, ceiling, f"{rel_path}: {actual} lines exceeds locked ceiling {ceiling}")

    def test_new_files_within_500_lines_pass_and_excluded_dirs_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_lines(root / "core" / "ok_core.py", 480)
            self._write_lines(root / "hooks" / "ok_hook.py", 500)
            self._write_lines(root / "plugins" / "harnesses" / "ok_harness.py", 220)
            self._write_lines(root / "scripts" / "ok_script.py", 120)
            self._write_lines(
                root / "plugins" / "dev-lead-panel" / "sidecars" / "panel" / "lib" / "ok.mjs",
                500,
            )
            self._write_lines(
                root / "plugins" / "dev-lead-panel" / "sidecars" / "panel" / "public" / "ok.js",
                300,
            )
            self._write_lines(
                root / "plugins" / "dev-lead-panel" / "sidecars" / "panel" / "public" / "ok.css",
                250,
            )
            # Excluded directories should not fail even when huge
            self._write_lines(root / "tests" / "huge_test.py", 1500)
            self._write_lines(root / "site" / "dist" / "bundle.js", 2500)

            res = self.mod.check_file_sizes(root, legacy_limits={})
            self.assertTrue(res.ok, res.errors)
            self.assertIn("7 source file(s) checked", res.detail)
            self.assertIn("0 legacy baseline(s) intact", res.detail)

    def test_new_file_over_500_lines_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_lines(root / "core" / "bloated_core.py", 501)
            self._write_lines(root / "hooks" / "bloated.py", 501)
            self._write_lines(root / "plugins" / "harnesses" / "bloated_harness.py", 505)
            self._write_lines(
                root / "plugins" / "dev-lead-panel" / "sidecars" / "panel" / "public" / "big.js",
                502,
            )

            res = self.mod.check_file_sizes(root, legacy_limits={})
            self.assertFalse(res.ok)
            self.assertEqual(len(res.errors), 4)
            joined = "\n".join(res.errors)
            self.assertIn("core/bloated_core.py: 501 lines exceeds hard limit of 500", joined)
            self.assertIn("hooks/bloated.py: 501 lines exceeds hard limit of 500", joined)
            self.assertIn("plugins/harnesses/bloated_harness.py: 505 lines exceeds hard limit of 500", joined)
            self.assertIn("public/big.js: 502 lines exceeds hard limit of 500", joined)
            self.assertIn("split into layered/pluggable modules", joined)

    def test_legacy_baseline_equal_or_smaller_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_lines(root / "hooks" / "legacy_equal.py", 800)
            self._write_lines(root / "scripts" / "legacy_shrunk.py", 650)

            res = self.mod.check_file_sizes(
                root,
                legacy_limits={
                    "hooks/legacy_equal.py": 800,
                    "scripts/legacy_shrunk.py": 700,
                },
            )
            self.assertTrue(res.ok, res.errors)
            self.assertIn("2 legacy baseline(s) intact", res.detail)

    def test_legacy_baseline_growing_by_one_line_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_lines(root / "hooks" / "legacy_grown.py", 801)

            res = self.mod.check_file_sizes(
                root,
                legacy_limits={"hooks/legacy_grown.py": 800},
            )
            self.assertFalse(res.ok)
            self.assertEqual(len(res.errors), 1)
            err = res.errors[0]
            self.assertIn("hooks/legacy_grown.py: 801 lines exceeds legacy baseline 800 (+1)", err)
            self.assertIn("shrink-only", err)
            self.assertIn("splitting", err)

    def test_cli_file_size_flag_on_temp_and_live_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_lines(root / "scripts" / "small.py", 50)
            ok_proc = subprocess.run(
                [sys.executable, str(CHECKER_PATH), "--repo-root", str(root), "--file-size"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)
            self.assertIn("[PASS] file-size", ok_proc.stdout)

            self._write_lines(root / "scripts" / "too_big.py", 501)
            fail_proc = subprocess.run(
                [sys.executable, str(CHECKER_PATH), "--repo-root", str(root), "--file-size"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(fail_proc.returncode, 1)
            self.assertIn("scripts/too_big.py", fail_proc.stderr)

        live_proc = subprocess.run(
            [sys.executable, str(CHECKER_PATH), "--file-size"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(live_proc.returncode, 0, live_proc.stderr)
        self.assertIn("[PASS] file-size", live_proc.stdout)
        expected_legacy_count = len(self.mod.LEGACY_LINE_LIMITS)
        self.assertIn("limit <= 500 lines", live_proc.stdout)
        self.assertIn(f"{expected_legacy_count} legacy baseline(s) intact", live_proc.stdout)


class TestArchitectureLayerAndBusinessTermGates(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_checker_module()

    def test_ast_layer_deps_allows_clean_core_and_blocks_new_forbidden_imports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            core_dir = root / "core"
            core_dir.mkdir(parents=True)
            (core_dir / "clean.py").write_text(
                "import json\nfrom .utils import now_ms\n",
                encoding="utf-8",
            )
            res_ok = self.mod.check_layer_dependencies(root, legacy_violations={})
            self.assertTrue(res_ok.ok, res_ok.errors)

            # Forbidden imports of plugins.*, hooks.*, runtime.* must FAIL immediately
            (core_dir / "bad_plugins.py").write_text("from plugins.harnesses import list_plugins\n", encoding="utf-8")
            (core_dir / "bad_hooks.py").write_text("import hooks.messages\n", encoding="utf-8")
            (core_dir / "bad_runtime.py").write_text("from runtime.service import daemon\n", encoding="utf-8")

            res_bad = self.mod.check_layer_dependencies(root, legacy_violations={})
            self.assertFalse(res_bad.ok)
            self.assertEqual(len(res_bad.errors), 3)
            joined = "\n".join(res_bad.errors)
            self.assertIn("core/bad_plugins.py:1", joined)
            self.assertIn("core/bad_hooks.py:1", joined)
            self.assertIn("core/bad_runtime.py:1", joined)

    def test_ast_layer_deps_ratchet_allows_shrink_and_blocks_growth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            core_dir = root / "core"
            core_dir.mkdir(parents=True)
            (core_dir / "legacy.py").write_text("from plugins import harnesses\n", encoding="utf-8")

            res_at = self.mod.check_layer_dependencies(
                root, legacy_violations={"core/legacy.py": {"plugins.harnesses": 1}},
            )
            self.assertTrue(res_at.ok, res_at.errors)
            self.assertEqual(res_at.warnings, [])

            # Single-line multi-alias smuggling (`from plugins import harnesses, evil`) MUST be blocked!
            (core_dir / "legacy.py").write_text(
                "from plugins import harnesses, evil\n",
                encoding="utf-8",
            )
            res_multi = self.mod.check_layer_dependencies(
                root, legacy_violations={"core/legacy.py": {"plugins.harnesses": 1}},
            )
            self.assertFalse(res_multi.ok)
            self.assertTrue(any("plugins.evil" in e for e in res_multi.errors))

            # Growing by 1 more forbidden import breaks the shrink-only ratchet
            (core_dir / "legacy.py").write_text(
                "from plugins import harnesses\nfrom plugins import harnesses\n",
                encoding="utf-8",
            )
            res_grow = self.mod.check_layer_dependencies(
                root, legacy_violations={"core/legacy.py": {"plugins.harnesses": 1}},
            )
            self.assertFalse(res_grow.ok)
            self.assertTrue(any("exceeds legacy ratchet baseline 1 (+1)" in e for e in res_grow.errors))

            # Shrinking below baseline passes AND emits a tighten warning
            (core_dir / "legacy.py").write_text("import json\n", encoding="utf-8")
            res_shrink = self.mod.check_layer_dependencies(
                root, legacy_violations={"core/legacy.py": {"plugins.harnesses": 1}},
            )
            self.assertTrue(res_shrink.ok, res_shrink.errors)
            self.assertTrue(any("can be tightened from 1 to 0" in w for w in res_shrink.warnings))

    def test_ast_layer_deps_blocks_dynamic_and_escaping_relative_imports_without_false_positives(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            core_dir = root / "core"
            sub_dir = core_dir / "sub"
            sub_dir.mkdir(parents=True)

            # Intra-core relative imports (`from .plugins` / `from ..runtime`) MUST be allowed!
            (core_dir / "ok_rel.py").write_text(
                "from .plugins import runner\nfrom .runtime import base\n",
                encoding="utf-8",
            )
            (sub_dir / "ok_sub.py").write_text(
                "from ..plugins import runner\nfrom ..runtime import base\n",
                encoding="utf-8",
            )
            res_ok = self.mod.check_layer_dependencies(root, legacy_violations={})
            self.assertTrue(res_ok.ok, res_ok.errors)

            # Dynamic imports (`importlib.import_module`, `import_module`, `__import__`, kwarg `name=`)
            # and path-based loaders (`spec_from_file_location`, `SourceFileLoader`, `runpy.run_path`, `run_module`)
            # targeting `plugins|hooks|runtime` MUST fail!
            (core_dir / "bad_dyn.py").write_text(
                "import importlib, importlib.util, importlib.machinery, runpy\n"
                "from pathlib import Path\n"
                "from importlib import import_module\n"
                '_HOOK_PATH = Path(__file__).resolve().parent.parent / "hooks" / "dev-lead-hook.py"\n'
                'importlib.import_module("plugins.harnesses")\n'
                'import_module(name="hooks.messages")\n'
                '__import__("runtime.service")\n'
                'importlib.import_module("..plugins.builtin")\n'
                'importlib.util.spec_from_file_location("m1", _HOOK_PATH)\n'
                'importlib.util.spec_from_file_location("m2", Path(__file__).parent / "plugins" / "x.py")\n'
                'importlib.machinery.SourceFileLoader("m3", "hooks/foo.py")\n'
                'runpy.run_path("runtime/daemon.py")\n'
                'runpy.run_module("plugins.custom_ext")\n',
                encoding="utf-8",
            )
            # Relative imports escaping `core/` MUST fail!
            (core_dir / "bad_rel.py").write_text(
                "from ..plugins import harnesses\n"
                "from .. import runtime\n",
                encoding="utf-8",
            )
            (sub_dir / "bad_sub_rel.py").write_text(
                "from ...hooks import messages\n",
                encoding="utf-8",
            )
            res_bad = self.mod.check_layer_dependencies(root, legacy_violations={})
            self.assertFalse(res_bad.ok)
            joined = "\n".join(res_bad.errors)
            for line_no in (5, 6, 7, 8, 9, 10, 11, 12, 13):
                self.assertIn(f"core/bad_dyn.py:{line_no}", joined)
            self.assertIn("core/bad_rel.py:1", joined)
            self.assertIn("core/bad_rel.py:2", joined)
            self.assertIn("core/sub/bad_sub_rel.py:1", joined)

    def test_ast_layer_deps_blocks_runtime_static_imports_of_hooks_or_concrete_plugins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            core_dir = root / "core"
            rt_dir = root / "runtime"
            rt_sub = rt_dir / "plugins"
            core_dir.mkdir(parents=True)
            rt_sub.mkdir(parents=True)

            (core_dir / "ok.py").write_text("import json\n", encoding="utf-8")
            (rt_dir / "ok.py").write_text("from core.utils import now_ms\n", encoding="utf-8")
            res_ok = self.mod.check_layer_dependencies(root, legacy_violations={})
            self.assertTrue(res_ok.ok, res_ok.errors)

            (rt_dir / "bad_hooks.py").write_text("import hooks.messages\n", encoding="utf-8")
            (rt_dir / "bad_builtin.py").write_text("from plugins.builtin.wecom_notifier import entry\n", encoding="utf-8")
            (rt_dir / "bad_harnesses.py").write_text("from plugins import harnesses\n", encoding="utf-8")
            (rt_sub / "bad_rel.py").write_text("from ...plugins.harnesses import installer\n", encoding="utf-8")

            res_bad = self.mod.check_layer_dependencies(root, legacy_violations={})
            self.assertFalse(res_bad.ok)
            joined = "\n".join(res_bad.errors)
            self.assertIn("runtime/bad_hooks.py:1", joined)
            self.assertIn("runtime/bad_builtin.py:1", joined)
            self.assertIn("runtime/bad_harnesses.py:1", joined)
            self.assertIn("runtime/plugins/bad_rel.py:1", joined)

    def test_core_business_terms_blocks_new_terms_and_enforces_ratchet(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            core_dir = root / "core"
            core_dir.mkdir(parents=True)
            (core_dir / "clean.py").write_text("POLICY = {'allow_actions': ['read', 'write']}\n", encoding="utf-8")
            res_ok = self.mod.check_core_business_terms(root, legacy_terms={})
            self.assertTrue(res_ok.ok, res_ok.errors)

            # Adding business/personal-tool terms into core/ must fail immediately
            (core_dir / "leaked.py").write_text(
                'TOOLS = ("sim-mgr", "adb", "hdc", "flutter", "cnb.cool", "wb-wecom", "lark-cli", "htalk")\n',
                encoding="utf-8",
            )
            res_bad = self.mod.check_core_business_terms(root, legacy_terms={})
            self.assertFalse(res_bad.ok)
            joined = "\n".join(res_bad.errors)
            for term in ("sim-mgr", "adb", "hdc", "flutter", "cnb.cool", "wb-wecom", "lark-cli", "htalk"):
                self.assertIn(f"`{term}`", joined)

            # `htalk` and variants in `runtime/` must ALSO fail immediately (zero tolerance)
            rt_dir = root / "runtime"
            rt_dir.mkdir(parents=True, exist_ok=True)
            (core_dir / "leaked.py").write_text("OK = True\n", encoding="utf-8")
            (rt_dir / "clean_rt.py").write_text("CHANNEL = 'generic'\n", encoding="utf-8")
            self.assertTrue(self.mod.check_core_business_terms(root, legacy_terms={}).ok)
            (rt_dir / "leaked_rt.py").write_text('LEGACY_PROTO = "HTALK_TOKEN"\n', encoding="utf-8")
            res_rt_bad = self.mod.check_core_business_terms(root, legacy_terms={})
            self.assertFalse(res_rt_bad.ok)
            self.assertTrue(any("runtime/leaked_rt.py:1" in e and "`htalk`" in e for e in res_rt_bad.errors))
            (rt_dir / "leaked_rt.py").unlink()

            # Ratchet allows at/below baseline, fails if count grows
            (core_dir / "leaked.py").write_text('CMD = "adb devices"\n', encoding="utf-8")
            res_ratchet_ok = self.mod.check_core_business_terms(
                root, legacy_terms={"core/leaked.py": {"adb": 1}},
            )
            self.assertTrue(res_ratchet_ok.ok, res_ratchet_ok.errors)

            (core_dir / "leaked.py").write_text('CMD1 = "adb devices"\nCMD2 = "adb shell"\n', encoding="utf-8")
            res_ratchet_fail = self.mod.check_core_business_terms(
                root, legacy_terms={"core/leaked.py": {"adb": 1}},
            )
            self.assertFalse(res_ratchet_fail.ok)
            self.assertTrue(any("exceeds legacy ratchet baseline 1 (+1)" in e for e in res_ratchet_fail.errors))

            # Regex-escaped dots (`cnb\.cool`) and underscore/env-var variants (`WB_WECOM_*`, `_ADB_*`, `sim_mgr`) MUST be caught!
            (core_dir / "leaked.py").write_text(
                'PAT = r"cnb\\.cool/org"\n'
                'ENV_KEY = "WB_WECOM_CONFIG_DIR"\n'
                '_ADB_CMD = "run_adb"\n'
                'HELPER = "sim_mgr"\n',
                encoding="utf-8",
            )
            res_variants = self.mod.check_core_business_terms(root, legacy_terms={})
            self.assertFalse(res_variants.ok)
            v_joined = "\n".join(res_variants.errors)
            self.assertIn("`cnb.cool`", v_joined)
            self.assertIn("`wb-wecom`", v_joined)
            self.assertIn("`adb`", v_joined)
            self.assertIn("`sim-mgr`", v_joined)

    def test_live_repo_policy_has_zero_exemptions_and_cli_flags_pass(self) -> None:
        self.assertEqual(
            self.mod.LEGACY_LAYER_VIOLATIONS,
            {},
            "Phase 2A requires LEGACY_LAYER_VIOLATIONS to remain empty (zero reverse core->plugins/hooks imports)",
        )
        self.assertEqual(
            self.mod.LEGACY_CORE_BUSINESS_TERMS,
            {},
            "Phase 2A requires LEGACY_CORE_BUSINESS_TERMS to remain empty (zero domain/product terms in core/)",
        )

        res_deps = self.mod.check_layer_dependencies(REPO_ROOT)
        self.assertTrue(res_deps.ok, res_deps.errors)
        self.assertIn("0 legacy ratchet entry/entries intact", res_deps.detail)

        res_terms = self.mod.check_core_business_terms(REPO_ROOT)
        self.assertTrue(res_terms.ok, res_terms.errors)
        self.assertIn("0 legacy ratchet entry/entries intact", res_terms.detail)

        proc = subprocess.run(
            [sys.executable, str(CHECKER_PATH), "--layer-deps", "--core-terms"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("[PASS] layer-deps", proc.stdout)
        self.assertIn("[PASS] core-terms", proc.stdout)
        self.assertEqual(proc.stdout.count("0 legacy ratchet entry/entries intact"), 2)


if __name__ == "__main__":
    unittest.main()
