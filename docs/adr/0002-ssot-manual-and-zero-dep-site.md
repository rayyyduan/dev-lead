# ADR-0002: `docs/manual/` 单一事实源与零依赖静态官网构建

## 状态

- **当前状态**：Accepted
- **决定日期**：2026-12-25
- **落地位置**：`docs/manual/`、`scripts/build-site.py`、`site/src/`、`.github/workflows/pages.yml`、`.github/workflows/ci.yml`

## 背景

`dev-lead` 同时需要面向仓库读者的 Markdown 完整产品说明书与面向用户的交互式在线文档官网。若单独维护两套文案，任何命令、配置项、架构或版本号变更都会导致说明书与官网快速漂移。

若为官网引入 Docusaurus / VitePress / MkDocs 等框架，则会打破仓库零外部运行时与构建依赖的克制原则，引入大量 npm/pip 供应链包与较慢的 CI 构建链。

## 决策

1. **文档单一事实源（SSOT）**：
   - 所有用户可见产品说明与操作手册统一编写在 `docs/manual/[0-9][0-9]-*.md`；
   - 站点版本号与元信息直接读取 `plugins/dev-lead-panel/plugin.json`，严禁在页面模板中硬编码文案或版本号。
2. **纯 Python stdlib 单文件官网构建器**：
   - `scripts/build-site.py` 读取 `docs/manual/` 与 `site/src/{template.html,styles.css,app.js}`，内置防 XSS Markdown→HTML 渲染器、全局唯一锚点及分段全文搜索索引；
   - 输出零外部 CDN、可本地离线打开的单文件 `site/dist/index.html`（`site/dist/` 加入 `.gitignore` 不提交入库）。
3. **自动部署与 CI 烟雾门禁**：
   - `.github/workflows/pages.yml` 监听 `main` 分支文档/站点路径自动构建并发布至 GitHub Pages；
   - `.github/workflows/ci.yml` 每次 `push` / `PR` 运行 `python3 scripts/build-site.py --out /tmp/dev-lead-site-smoke.html`，确保任何改动都不会弄挂官网构建。

## 放弃的备选方案与原因

- **Docusaurus / VitePress / Nextra 等前端静态站框架**：需引入数百个 npm 依赖与锁文件，违背零外部依赖原则且增加维护负担。
- **独立维护静态 HTML 官网与 Markdown 文档**：文案必然双写漂移，每次改功能需双倍校对。
- **将编译产物 `site/dist/index.html` 提交至 Git**：产生大体积无意义 diff 与合并冲突，污染提交历史。

## 后果与回滚代价

- **正面后果**：文档即官网、零漂移；本地 1 秒内完成离线单文件编译预览；CI 自动兜底缺失章节与渲染异常；零第三方供应链风险。
- **负面后果**：内置渲染器仅覆盖标准 Markdown 文档子集（不含 MDX 等动态组件），复杂排版需遵守既有约定。
- **回滚代价**：极低。`docs/manual/` 为标准 Markdown，随时可无损迁移至任意静态站框架，只需替换 `scripts/build-site.py` 与 `site/`。
