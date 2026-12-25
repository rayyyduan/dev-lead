"""Unit and integration tests for scripts/build-site.py and site/src assets."""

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

    def test_script_is_executable(self) -> None:
        mode = BUILDER_PATH.stat().st_mode
        self.assertTrue(bool(mode & stat.S_IXUSR), "scripts/build-site.py must have +x")

    def test_chapter_discovery_sorting_and_metadata_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs_dir = Path(tmp) / "manual"
            docs_dir.mkdir()

            # Non-chapter files that must be ignored
            (docs_dir / "README.md").write_text("# Index\nIgnored\n", encoding="utf-8")
            (docs_dir / "draft.md").write_text("# Draft\nIgnored\n", encoding="utf-8")
            (docs_dir / "1-bad-prefix.md").write_text("# Short\nIgnored\n", encoding="utf-8")
            (docs_dir / "02-subdir.md").mkdir()

            # Create chapters intentionally out of order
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
                "# 决策工作台\n\n"
                "没有导语引用块，直接开始正文。\n\n"
                "## 快捷键\n\n按 `J` / `K` 切换。\n",
                encoding="utf-8",
            )

            chapters = self.mod.load_chapters(docs_dir)
            self.assertEqual(
                [ch.filename for ch in chapters],
                ["01-quickstart.md", "02-panel.md", "03-ops.md"],
            )
            self.assertEqual([ch.number for ch in chapters], ["01", "02", "03"])

            # Chapter 1 metadata & lead extraction
            ch1 = chapters[0]
            self.assertEqual(ch1.title, "快速上手 dev-lead")
            self.assertIn("<code>dev-lead</code>", ch1.title_html)
            self.assertIn("五分钟完成四端安装", ch1.lead)
            self.assertIn("支持 Antigravity", ch1.lead)
            # Lead blockquote should be extracted, not duplicated in body_html
            self.assertNotIn("五分钟完成四端安装", ch1.body_html)
            self.assertEqual(
                [(h.level, h.text) for h in ch1.headings],
                [(2, "安装步骤"), (3, "环境变量（DEV_LEAD_HOME）")],
            )

            # Chapter 2 without lead blockquote
            self.assertEqual(chapters[1].lead, "")
            self.assertIn("直接开始正文", chapters[1].body_html)

            # Chapter 3 callout immediately after H1 stays in body as callout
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

        # Inline formatting & snake_case protection
        self.assertIn("<strong>粗体</strong>", body)
        self.assertIn("<em>斜体</em>", body)
        self.assertIn("<strong><em>粗斜体</em></strong>", body)
        self.assertIn("<del>删除线</del>", body)
        self.assertIn("<code>inline_code</code>", body)
        self.assertIn("DEV_LEAD_HOME", body)
        self.assertIn("foo_bar_baz", body)
        self.assertNotIn("<em>LEAD</em>", body)
        self.assertNotIn("<em>bar</em>", body)

        # Table wrapper, alignments, pipe inside code & escaped pipe
        self.assertIn('<div class="table-wrap"><table>', body)
        self.assertIn('style="text-align:left"', body)
        self.assertIn('style="text-align:center"', body)
        self.assertIn('style="text-align:right"', body)
        self.assertIn("<code>cat-latex | cat-plain</code>", body)
        self.assertIn("风格切换 | 支持降级", body)

        # Code blocks with language label, copy button, and escaped HTML
        self.assertIn('data-lang="bash"', body)
        self.assertIn('<span class="code-lang">bash</span>', body)
        self.assertIn("data-copy-code", body)
        self.assertIn("echo &quot;hello &lt;world&gt;&quot;", body)
        self.assertIn('data-lang="text"', body)
        # Comment inside bash fence must NOT become a heading in TOC
        heading_texts = [h.text for h in parsed["headings"]]
        self.assertNotIn("这不是 Markdown 标题", heading_texts)
        self.assertEqual(heading_texts, ["表格能力", "代码块", "列表与引用"])

        # Lists (nested, task items, custom start)
        self.assertIn("<ul>", body)
        self.assertIn('<ol start="3">', body)
        self.assertIn('class="task-box checked"', body)
        self.assertIn('class="task-box"', body)

        # Blockquote & callout & h4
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

        # Raw HTML never emitted unescaped
        self.assertNotIn("<script>", body)
        self.assertNotIn("<script>", parsed["title_html"])
        self.assertNotIn("<img src=x", body)
        self.assertNotIn("<svg ", body)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", parsed["title_html"])
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", body)

        # Safe links preserved with expected attributes
        self.assertIn(
            '<a href="https://github.com/rayyyduan/dev-lead" title="仓库" '
            'target="_blank" rel="noopener noreferrer">安全外链</a>',
            body,
        )
        self.assertIn('<a href="#01-xss--safe-sec">安全锚点</a>', body)
        self.assertIn('<a href="../README.md">安全相对路径</a>', body)
        self.assertIn('<a href="#02-next--细节">章节互跳</a>', body)

        # Dangerous URLs completely stripped from href/src
        for forbidden in ("javascript:", "vbscript:", "data:text/html", "//evil.example"):
            self.assertNotIn(forbidden, body.lower())
        # Link labels still rendered safely as plain text
        for label in ("危险JS", "大写JS", "实体JS", "危险Data", "恶意图片"):
            self.assertIn(label, body)

        # JSON script serialization prevents </script> and <!-- breakout
        serialized = self.mod.serialize_json_for_script({"payload": "</script><!-- test -->"})
        self.assertNotIn("</script>", serialized.lower())
        self.assertNotIn("<!--", serialized)
        decoded = json.loads(serialized)
        self.assertEqual(decoded["payload"], "</script><!-- test -->")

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
            all_ids = [ch.slug for ch in chapters]
            for ch in chapters:
                all_ids.extend(h.id for h in ch.headings)

            self.assertEqual(len(all_ids), len(set(all_ids)), f"Duplicate IDs found: {all_ids}")
            ch1_ids = [h.id for h in chapters[0].headings]
            ch2_ids = [h.id for h in chapters[1].headings]
            self.assertEqual(
                ch1_ids,
                ["01-intro--常见问题", "01-intro--常见问题-2", "01-intro--常见问题-3"],
            )
            self.assertEqual(
                ch2_ids,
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

            chapters = self.mod.load_chapters(docs_dir)
            segments = chapters[0].search_segments
            self.assertEqual(len(segments), 3)

            intro_seg, install_seg, fix_seg = segments
            self.assertEqual(intro_seg["headingLevel"], 1)
            self.assertEqual(intro_seg["sectionId"], "01-start")
            self.assertIn("alpha-token", intro_seg["text"])
            self.assertNotIn("**", intro_seg["text"])
            self.assertNotIn("<strong>", intro_seg["text"])

            self.assertEqual(install_seg["heading"], "安装方式")
            self.assertEqual(install_seg["sectionId"], "01-start--安装方式")
            self.assertIn("--harness claude", install_seg["text"])
            self.assertIn("仓库", install_seg["text"])
            self.assertNotIn("<a ", install_seg["text"])

            self.assertEqual(fix_seg["heading"], "排错清单")
            self.assertEqual(fix_seg["headingLevel"], 3)
            self.assertIn("DEV_LEAD_PANEL_PORT", fix_seg["text"])

    def test_version_sync_from_plugin_json_and_single_file_integrity(self) -> None:
        live_plugin = json.loads(PLUGIN_JSON_PATH.read_text(encoding="utf-8"))
        live_version = live_plugin["version"]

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

            # 1. Build using repo's live plugin.json via CLI
            out_live = tmp_path / "dist" / "index.html"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(BUILDER_PATH),
                    "--docs-dir",
                    str(docs_dir),
                    "--out",
                    str(out_live),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"CLI failed: {proc.stderr}")
            self.assertTrue(out_live.is_file())

            html_live = out_live.read_text(encoding="utf-8")
            self.assertIn(f"v{live_version}", html_live)
            self.assertIn('rel="icon"', html_live)
            self.assertIn("data:image/svg+xml,", html_live)
            self.assertIn("<style>", html_live)
            self.assertIn("color-scheme: light;", html_live)
            self.assertIn("color-scheme: dark;", html_live)
            self.assertIn('html[data-theme="dark"]', html_live)
            self.assertIn(".table-wrap td code", html_live)
            self.assertIn("white-space: nowrap;", html_live)
            self.assertIn("#faf9f5", html_live)  # Paper Light background
            self.assertIn("#a85d22", html_live)  # Paper Light caramel amber
            self.assertIn("#151412", html_live)  # Obsidian Dark background
            self.assertIn("#d69b5a", html_live)  # Obsidian Dark warm gold
            self.assertIn("?theme=", html_live.replace("params.get('theme')", "?theme="))
            self.assertIn("params.get('theme')", html_live)
            self.assertIn('data-harness="antigravity"', html_live)
            self.assertIn('data-harness="claude"', html_live)
            self.assertIn('data-harness="codex"', html_live)
            self.assertIn('data-harness="cursor"', html_live)

            # No unresolved template placeholders
            self.assertIsNone(re.search(r"\{\{[A-Z0-9_]+\}\}", html_live))

            # Zero external CDN stylesheets or scripts
            self.assertIsNone(re.search(r'<link[^>]+href=["\']https?://', html_live, re.IGNORECASE))
            self.assertIsNone(re.search(r'<script[^>]+src=["\']https?://', html_live, re.IGNORECASE))
            self.assertNotIn("@import url(", html_live)

            # Embedded JSON matches both chapters and live version
            site_data = _extract_site_data_json(html_live)
            self.assertEqual(site_data["version"], live_version)
            self.assertEqual(len(site_data["chapters"]), 2)
            self.assertGreaterEqual(len(site_data["searchIndex"]), 4)

            # 2. Build using custom plugin.json version to confirm dynamic SSOT sync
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
            out_custom = tmp_path / "custom" / "index.html"
            proc2 = subprocess.run(
                [
                    sys.executable,
                    str(BUILDER_PATH),
                    "--docs-dir",
                    str(docs_dir),
                    "--out",
                    str(out_custom),
                    "--plugin-json",
                    str(custom_plugin),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc2.returncode, 0, f"Custom build failed: {proc2.stderr}")
            html_custom = out_custom.read_text(encoding="utf-8")
            self.assertIn("v9.8.7", html_custom)
            self.assertIn("https://github.com/example/custom-lead", html_custom)
            self.assertEqual(_extract_site_data_json(html_custom)["version"], "9.8.7")

    def test_missing_or_empty_docs_dir_returns_nonzero_with_clear_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            out_path = tmp_path / "out.html"

            # Case 1: non-existent directory
            proc_missing = subprocess.run(
                [
                    sys.executable,
                    str(BUILDER_PATH),
                    "--docs-dir",
                    str(tmp_path / "does-not-exist"),
                    "--out",
                    str(out_path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc_missing.returncode, 0)
            self.assertIn("No numbered chapter files", proc_missing.stderr)
            self.assertFalse(out_path.exists())

            # Case 2: empty directory
            empty_dir = tmp_path / "empty"
            empty_dir.mkdir()
            proc_empty = subprocess.run(
                [
                    sys.executable,
                    str(BUILDER_PATH),
                    "--docs-dir",
                    str(empty_dir),
                    "--out",
                    str(out_path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc_empty.returncode, 0)
            self.assertIn("No numbered chapter files", proc_empty.stderr)

            # Case 3: only README.md present
            readme_only = tmp_path / "readme_only"
            readme_only.mkdir()
            (readme_only / "README.md").write_text("# Manual Index\n", encoding="utf-8")
            proc_readme = subprocess.run(
                [
                    sys.executable,
                    str(BUILDER_PATH),
                    "--docs-dir",
                    str(readme_only),
                    "--out",
                    str(out_path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc_readme.returncode, 0)
            self.assertIn("No numbered chapter files", proc_readme.stderr)

    def test_pages_workflow_and_gitignore_configured(self) -> None:
        self.assertTrue(PAGES_WORKFLOW_PATH.is_file(), ".github/workflows/pages.yml missing")
        wf = PAGES_WORKFLOW_PATH.read_text(encoding="utf-8")
        for expected in (
            "docs/manual/**",
            "site/src/**",
            "scripts/build-site.py",
            "plugins/dev-lead-panel/plugin.json",
            "workflow_dispatch",
            "python3 scripts/build-site.py --out site/dist/index.html",
            "actions/upload-pages-artifact@v3",
            "actions/deploy-pages@v4",
        ):
            self.assertIn(expected, wf)

        gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("site/dist/", gitignore)

    def test_frontend_js_syntax_valid_with_node(self) -> None:
        js_path = SITE_SRC_DIR / "app.js"
        self.assertTrue(js_path.is_file())
        proc = subprocess.run(
            ["node", "--check", str(js_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")


if __name__ == "__main__":
    unittest.main()
