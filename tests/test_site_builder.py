"""Unit and integration tests for scripts/build-site.py and dual-page site/src assets."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BUILDER_PATH = REPO_ROOT / "scripts" / "build-site.py"
SITE_SRC_DIR = REPO_ROOT / "site" / "src"
PLUGIN_JSON_PATH = REPO_ROOT / "plugins" / "dev-lead-panel" / "plugin.json"
PAGES_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "pages.yml"
CI_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _load_builder_module():
    spec = importlib.util.spec_from_file_location("build_site", BUILDER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _extract_site_data_json(html_text: str) -> dict:
    match = re.search(
        r'<script id="dev-lead-site-data" type="application/json">(.*?)</script>',
        html_text,
        re.DOTALL,
    )
    assert match is not None, "Embedded site data script tag not found"
    return json.loads(match.group(1))


class SiteBuilderUnitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_builder_module()

    def test_script_is_executable_and_within_line_limit(self) -> None:
        if os.name != "nt":
            mode = BUILDER_PATH.stat().st_mode
            self.assertTrue(bool(mode & stat.S_IXUSR), "scripts/build-site.py must have +x")
        line_count = len(BUILDER_PATH.read_text(encoding="utf-8").splitlines())
        self.assertLessEqual(line_count, 450, f"scripts/build-site.py is {line_count} lines (limit <= 450)")

    def test_chapter_discovery_sorting_and_metadata_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs_dir = Path(tmp) / "manual"
            docs_dir.mkdir()

            (docs_dir / "README.md").write_text("# Index\nIgnored\n", encoding="utf-8")
            (docs_dir / "draft.md").write_text("# Draft\nIgnored\n", encoding="utf-8")
            (docs_dir / "1-bad-prefix.md").write_text("# Short\nIgnored\n", encoding="utf-8")
            (docs_dir / "02-subdir.md").mkdir()

            (docs_dir / "03-ops.md").write_text(
                "# 运维与排障\n\n> [!TIP]\n> 这条提示块不应被吞作导语。\n\n## 日志定位\n\n查看 `events.jsonl`。\n",
                encoding="utf-8",
            )
            (docs_dir / "01-quickstart.md").write_text(
                "# 快速上手 `dev-lead`\n\n"
                "> 五分钟完成四端安装并启动首个研发大管家。\n"
                "> 支持 Antigravity 与 Claude Code。\n\n"
                "## 安装步骤\n\n执行 `./install.sh`。\n\n"
                "### 环境变量（`DEV_LEAD_HOME`）\n\n设置 `DEV_LEAD_HOME`。\n",
                encoding="utf-8",
            )
            (docs_dir / "02-panel.md").write_text(
                "# 决策工作台\n\n没有导语引用块，直接开始正文。\n\n## 快捷键\n\n按 `J` / `K` 切换。\n",
                encoding="utf-8",
            )

            chapters = self.mod.load_chapters(docs_dir)
            self.assertEqual(
                [ch.filename for ch in chapters],
                ["01-quickstart.md", "02-panel.md", "03-ops.md"],
            )
            self.assertEqual([ch.number for ch in chapters], ["01", "02", "03"])

            ch1 = chapters[0]
            self.assertEqual(ch1.title, "快速上手 dev-lead")
            self.assertIn("<code>dev-lead</code>", ch1.title_html)
            self.assertIn("五分钟完成四端安装", ch1.lead)
            self.assertNotIn("五分钟完成四端安装", ch1.body_html)
            self.assertEqual(
                [(h.level, h.text) for h in ch1.headings],
                [(2, "安装步骤"), (3, "环境变量（DEV_LEAD_HOME）")],
            )
            self.assertEqual(chapters[1].lead, "")
            self.assertEqual(chapters[2].lead, "")
            self.assertIn('class="callout callout-tip"', chapters[2].body_html)

    def test_markdown_tables_code_lists_quotes_and_inline_formatting(self) -> None:
        md = """# 渲染测试

包含 **粗体**、*斜体*、***粗斜体***、~~删除线~~、`inline_code` 与 snake_case 标识符 DEV_LEAD_HOME 和 foo_bar_baz。

## 表格能力

| 环境变量 | 默认值 | 说明 |
| :--- | :---: | ---: |
| `DEV_LEAD_STYLE` | `cat-latex | cat-plain` | 风格切换 \\| 支持降级 |
| `DEV_LEAD_STALL_MINUTES` | 25 | 停滞阈值 |

## 代码块

```bash
# 这不是 Markdown 标题
echo "hello <world>"
```

~~~
plain fenced code
~~~

## 列表与引用

- 无序项一
  - 嵌套无序项
  1. 嵌套有序项
- [x] 已完成任务
- [ ] 待办任务

3. 从三开始的有序项
4. 第四项

> 普通引用块
> 第二行内容

> [!WARNING]
> 注意检查 `state.md` 归属锁。

#### 四级标题
"""
        parsed = self.mod.render_markdown(md, chapter_slug="01-render", chapter_number="01")
        body = parsed["html"]

        self.assertIn("<strong>粗体</strong>", body)
        self.assertIn("<em>斜体</em>", body)
        self.assertIn("<strong><em>粗斜体</em></strong>", body)
        self.assertIn("<del>删除线</del>", body)
        self.assertIn("<code>inline_code</code>", body)
        self.assertIn("DEV_LEAD_HOME", body)
        self.assertIn("foo_bar_baz", body)
        self.assertNotIn("<em>LEAD</em>", body)
        self.assertNotIn("<em>bar</em>", body)

        self.assertIn('<div class="table-wrap"><table>', body)
        self.assertIn('style="text-align:left"', body)
        self.assertIn('style="text-align:center"', body)
        self.assertIn('style="text-align:right"', body)
        self.assertIn("<code>cat-latex | cat-plain</code>", body)
        self.assertIn("风格切换 | 支持降级", body)

        self.assertIn('data-lang="bash"', body)
        self.assertIn('<span class="code-lang">bash</span>', body)
        self.assertIn("data-copy-code", body)
        self.assertIn("echo &quot;hello &lt;world&gt;&quot;", body)
        self.assertIn('data-lang="text"', body)
        self.assertEqual([h.text for h in parsed["headings"]], ["表格能力", "代码块", "列表与引用"])

        self.assertIn("<ul>", body)
        self.assertIn('<ol start="3">', body)
        self.assertIn('class="task-box checked"', body)
        self.assertIn('class="task-box"', body)
        self.assertIn("<blockquote><p>普通引用块", body)
        self.assertIn('class="callout callout-warning"', body)
        self.assertIn('<p class="callout-title">注意</p>', body)
        self.assertIn("<h4 id=", body)

    def test_xss_sanitization_and_safe_links(self) -> None:
        md = (
            "# XSS <script>alert(1)</script>\n\n"
            "正文 <img src=x onerror=alert(1)> 与 <svg onload=alert(2)>。\n\n"
            "- [安全外链](https://github.com/rayyyduan/dev-lead \"仓库\")\n"
            "- [安全锚点](#safe-sec)\n"
            "- [安全相对路径](../README.md)\n"
            "- [章节互跳](./02-next.md#细节)\n"
            "- [危险JS](javascript:alert(1))\n"
            "- [大写JS](JaVaScRiPt:alert(2))\n"
            "- [制表符JS](java\tscript:alert(3))\n"
            "- [实体JS](&#106;avascript:alert(4))\n"
            "- [十六进制实体JS](&#x6A;avascript:alert(5))\n"
            "- [危险Data](data:text/html,<script>alert(6)</script>)\n"
            "- [危险VBS](vbscript:msgbox(1))\n"
            "- [协议相对](//evil.example/x.js)\n"
            "- ![恶意图片](javascript:alert(7))\n\n"
            "## Safe Sec\n\n"
            "闭合标签攻击测试：</script><script>alert('pwn')</script> 和 <!-- comment -->\n"
        )
        parsed = self.mod.render_markdown(
            md,
            chapter_slug="01-xss",
            chapter_number="01",
            chapter_file_map={"02-next.md": "02-next"},
            extract_chapter_header=True,
        )
        body = parsed["html"]

        self.assertNotIn("<script>", body)
        self.assertNotIn("<script>", parsed["title_html"])
        self.assertNotIn("<img src=x", body)
        self.assertNotIn("<svg ", body)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", parsed["title_html"])
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", body)

        self.assertIn(
            '<a href="https://github.com/rayyyduan/dev-lead" title="仓库" '
            'target="_blank" rel="noopener noreferrer">安全外链</a>',
            body,
        )
        self.assertIn('<a href="#01-xss--safe-sec">安全锚点</a>', body)
        self.assertIn('<a href="../README.md">安全相对路径</a>', body)
        self.assertIn('<a href="#02-next--细节">章节互跳</a>', body)

        for forbidden in ("javascript:", "vbscript:", "data:text/html", "//evil.example"):
            self.assertNotIn(forbidden, body.lower())
        for label in ("危险JS", "大写JS", "实体JS", "危险Data", "恶意图片"):
            self.assertIn(label, body)

        serialized = self.mod.serialize_json_for_script({"payload": "</script><!-- test -->"})
        self.assertNotIn("</script>", serialized.lower())
        self.assertNotIn("<!--", serialized)
        self.assertEqual(json.loads(serialized)["payload"], "</script><!-- test -->")

    def test_anchor_uniqueness_within_and_across_chapters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs_dir = Path(tmp)
            (docs_dir / "01-intro.md").write_text(
                "# 第一章\n\n## 常见问题\n\nA\n\n## 常见问题\n\nB\n\n### 常见问题\n\nC\n",
                encoding="utf-8",
            )
            (docs_dir / "02-advanced.md").write_text(
                "# 第二章\n\n## 常见问题\n\nD\n\n### 配置项\n\nE\n\n### 配置项\n\nF\n",
                encoding="utf-8",
            )
            chapters = self.mod.load_chapters(docs_dir)
            all_ids = [ch.slug for ch in chapters] + [h.id for ch in chapters for h in ch.headings]
            self.assertEqual(len(all_ids), len(set(all_ids)), f"Duplicate IDs found: {all_ids}")
            self.assertEqual(
                [h.id for h in chapters[0].headings],
                ["01-intro--常见问题", "01-intro--常见问题-2", "01-intro--常见问题-3"],
            )
            self.assertEqual(
                [h.id for h in chapters[1].headings],
                ["02-advanced--常见问题", "02-advanced--配置项", "02-advanced--配置项-2"],
            )

    def test_search_index_generation_plain_text_and_sections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs_dir = Path(tmp)
            (docs_dir / "01-start.md").write_text(
                "# 快速入门\n\n"
                "> 这是 **导语** 里的关键词 `alpha-token`。\n\n"
                "## 安装方式\n\n"
                "运行 `./install.sh --harness claude` 并查看 [仓库](https://example.com)。\n\n"
                "### 排错清单\n\n"
                "| 现象 | 解法 |\n| --- | --- |\n| 端口冲突 | 改用 `DEV_LEAD_PANEL_PORT` |\n",
                encoding="utf-8",
            )
            segments = self.mod.load_chapters(docs_dir)[0].search_segments
            self.assertEqual(len(segments), 3)
            self.assertEqual(segments[0]["headingLevel"], 1)
            self.assertIn("alpha-token", segments[0]["text"])
            self.assertNotIn("**", segments[0]["text"])
            self.assertEqual(segments[1]["sectionId"], "01-start--安装方式")
            self.assertIn("--harness claude", segments[1]["text"])
            self.assertEqual(segments[2]["headingLevel"], 3)
            self.assertIn("DEV_LEAD_PANEL_PORT", segments[2]["text"])

    def test_dual_page_build_separation_version_ssot_and_legacy_out(self) -> None:
        live_version = json.loads(PLUGIN_JSON_PATH.read_text(encoding="utf-8"))["version"]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            docs_dir = tmp_path / "docs"
            docs_dir.mkdir()
            (docs_dir / "01-guide.md").write_text(
                "# 使用指南\n\n> 简洁可靠的研发大管家。\n\n## 核心命令\n\n运行 `/dev-lead`。\n",
                encoding="utf-8",
            )
            (docs_dir / "02-panel.md").write_text(
                "# 面板操作\n\n## 快捷键\n\n按 `O` 打开在途总览。\n",
                encoding="utf-8",
            )

            # 1. Dual-page --out-dir build using live plugin.json
            dist_dir = tmp_path / "dist"
            proc = subprocess.run(
                [sys.executable, str(BUILDER_PATH), "--docs-dir", str(docs_dir), "--out-dir", str(dist_dir)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"Dual-page CLI failed: {proc.stderr}")
            index_file = dist_dir / "index.html"
            docs_file = dist_dir / "docs.html"
            self.assertTrue(index_file.is_file())
            self.assertTrue(docs_file.is_file())
            self.assertTrue((dist_dir / ".nojekyll").is_file())

            index_html = index_file.read_text(encoding="utf-8")
            docs_html = docs_file.read_text(encoding="utf-8")

            # Shared invariants across BOTH pages
            for page_name, page_html in (("index.html", index_html), ("docs.html", docs_html)):
                self.assertIn(f"v{live_version}", page_html, page_name)
                self.assertIn('rel="icon"', page_html, page_name)
                self.assertIn("data:image/svg+xml,", page_html, page_name)
                self.assertIn("dev-lead-site-theme", page_html, page_name)
                self.assertIn("params.get('theme')", page_html, page_name)
                self.assertIn("color-scheme: light;", page_html, page_name)
                self.assertIn("color-scheme: dark;", page_html, page_name)
                self.assertIn('html[data-theme="dark"]', page_html, page_name)
                self.assertIn("#faf9f5", page_html, page_name)
                self.assertIn("#a85d22", page_html, page_name)
                self.assertIn("#151412", page_html, page_name)
                self.assertIn("#d69b5a", page_html, page_name)
                self.assertIsNone(re.search(r"\{\{[A-Z0-9_]+\}\}", page_html), page_name)
                self.assertIsNone(re.search(r'<link[^>]+href=["\']https?://', page_html, re.I), page_name)
                self.assertIsNone(re.search(r'<script[^>]+src=["\']https?://', page_html, re.I), page_name)
                self.assertNotIn("@import url(", page_html, page_name)

            # Landing page (index.html) structure & strict separation from docs dump
            self.assertIn('class="page-landing"', index_html)
            self.assertIn('id="hero-shot-img"', index_html)
            self.assertIn('data-shot="decisions"', index_html)
            self.assertIn('data-shot="overview"', index_html)
            self.assertIn('assets/panel-decisions-light.png', index_html)
            self.assertIn('assets/panel-decisions-dark.png', index_html)
            self.assertIn('assets/panel-overview-light.png', index_html)
            self.assertIn('assets/panel-overview-dark.png', index_html)
            self.assertIn('href="docs.html"', index_html)
            self.assertIn('data-harness="antigravity"', index_html)
            self.assertIn('data-harness="claude"', index_html)
            self.assertIn('data-harness="codex"', index_html)
            self.assertIn('data-harness="cursor"', index_html)
            self.assertNotIn('id="dev-lead-site-data"', index_html)

            # Static assets copied cleanly to dist/assets/
            for asset_name in (
                "panel-decisions-light.png",
                "panel-decisions-dark.png",
                "panel-overview-light.png",
                "panel-overview-dark.png",
            ):
                asset_path = dist_dir / "assets" / asset_name
                self.assertTrue(asset_path.is_file(), f"Missing copied asset: {asset_name}")
                self.assertGreater(asset_path.stat().st_size, 1024, f"Asset too small: {asset_name}")
                self.assertLess(asset_path.stat().st_size, 1024 * 1024, f"Asset exceeds 1 MiB: {asset_name}")

            # Landing page plain-language red-lines (no internal jargon or historical comparisons)
            self.assertIn('class="phone-card"', index_html)
            self.assertIn('class="collab-card"', index_html)
            body_match = re.search(r"<body[^>]*>(.*?)</body>", index_html, re.DOTALL | re.I)
            assert body_match is not None
            visible_landing = re.sub(r"<script[^>]*>.*?</script>", "", body_match.group(1), flags=re.DOTALL | re.I)
            for forbidden_term in (
                "Schema", "ADR", "WAL", "SQLite", "UDS", "MCP", "Hook", "Sidecar",
                "devlead_worker", "devlead_reviewer", "棘轮", "省了", "提速", "瘦身",
                "ChannelPort", "chat_id", "lead_", "reply_token", "passive_watch", "HTalk",
            ):
                self.assertNotIn(forbidden_term, visible_landing, f"Forbidden term in landing page: {forbidden_term}")

            # Docs page (docs.html) structure & strict separation from landing
            self.assertIn('class="page-docs"', docs_html)
            self.assertIn('href="index.html"', docs_html)
            self.assertIn('id="article-root"', docs_html)
            self.assertIn('id="toc-nav"', docs_html)
            self.assertIn('id="search-modal"', docs_html)
            self.assertIn(".table-wrap td code", docs_html)
            self.assertIn("white-space: nowrap;", docs_html)
            self.assertNotIn('id="hero-shot-img"', docs_html)
            self.assertNotIn('class="phone-card"', docs_html)
            self.assertNotIn('class="collab-card"', docs_html)

            site_data = _extract_site_data_json(docs_html)
            self.assertEqual(site_data["version"], live_version)
            self.assertEqual(len(site_data["chapters"]), 2)
            self.assertGreaterEqual(len(site_data["searchIndex"]), 4)

            # 2. Custom plugin.json version sync + legacy --out single-file compatibility
            custom_plugin = tmp_path / "plugin.json"
            custom_plugin.write_text(
                json.dumps(
                    {
                        "name": "dev-lead-panel",
                        "version": "9.8.7",
                        "repository": "https://github.com/example/custom-lead",
                        "description": "Custom test manifest",
                    }
                ),
                encoding="utf-8",
            )
            custom_dist = tmp_path / "custom_dist"
            proc_custom = subprocess.run(
                [
                    sys.executable, str(BUILDER_PATH),
                    "--docs-dir", str(docs_dir),
                    "--out-dir", str(custom_dist),
                    "--plugin-json", str(custom_plugin),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_custom.returncode, 0, proc_custom.stderr)
            self.assertIn("v9.8.7", (custom_dist / "index.html").read_text(encoding="utf-8"))
            self.assertIn("https://github.com/example/custom-lead", (custom_dist / "index.html").read_text(encoding="utf-8"))
            self.assertEqual(_extract_site_data_json((custom_dist / "docs.html").read_text(encoding="utf-8"))["version"], "9.8.7")

            legacy_out = tmp_path / "legacy" / "manual.html"
            proc_legacy = subprocess.run(
                [sys.executable, str(BUILDER_PATH), "--docs-dir", str(docs_dir), "--out", str(legacy_out)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_legacy.returncode, 0, proc_legacy.stderr)
            self.assertTrue(legacy_out.is_file())
            self.assertEqual(_extract_site_data_json(legacy_out.read_text(encoding="utf-8"))["version"], live_version)

    def test_missing_or_empty_docs_dir_returns_nonzero_with_clear_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            out_dir = tmp_path / "dist"

            for target in (tmp_path / "missing", tmp_path / "empty", tmp_path / "readme_only"):
                if target.name != "missing":
                    target.mkdir()
                if target.name == "readme_only":
                    (target / "README.md").write_text("# Manual Index\n", encoding="utf-8")
                proc = subprocess.run(
                    [sys.executable, str(BUILDER_PATH), "--docs-dir", str(target), "--out-dir", str(out_dir)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("No numbered chapter files", proc.stderr)
            self.assertFalse(out_dir.exists())

    def test_workflows_gitignore_js_syntax_and_plain_copy_rules(self) -> None:
        pages_wf = PAGES_WORKFLOW_PATH.read_text(encoding="utf-8")
        for expected in (
            "docs/manual/**",
            "site/src/**",
            "scripts/build-site.py",
            "plugins/dev-lead-panel/plugin.json",
            "workflow_dispatch",
            "python3 scripts/build-site.py --out-dir site/dist",
            "actions/upload-pages-artifact@v3",
            "actions/deploy-pages@v4",
        ):
            self.assertIn(expected, pages_wf)

        ci_wf = CI_WORKFLOW_PATH.read_text(encoding="utf-8")
        for expected_ci in (
            "ubuntu-latest",
            "macos-latest",
            "windows-latest",
            "--plugin-manifests",
            "scripts/build-site.py",
            "index.html",
            "docs.html",
            ".nojekyll",
            "real-cli-e2e",
            "scripts/e2e_real_clis.py",
        ):
            self.assertIn(expected_ci, ci_wf)

        self.assertIn("site/dist/", (REPO_ROOT / ".gitignore").read_text(encoding="utf-8"))

        for js_name in ("landing.js", "docs.js"):
            js_path = SITE_SRC_DIR / js_name
            self.assertTrue(js_path.is_file(), f"Missing {js_name}")
            proc = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, f"node --check failed for {js_name}: {proc.stderr}")

        cliche_re = re.compile(r"(不是|不只是|不仅是|不再是|并非|与其说)[^\n。！？；]{0,40}(而是|更是|不如说)")
        for src_file in SITE_SRC_DIR.iterdir():
            if src_file.is_file():
                content = src_file.read_text(encoding="utf-8")
                self.assertIsNone(cliche_re.search(content), f"AI cliché phrasing found in {src_file.name}")


if __name__ == "__main__":
    unittest.main()
