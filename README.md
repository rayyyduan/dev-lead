# dev-lead

Multi-harness Dev Lead workflow (Antigravity, Claude Code, Codex, Cursor) backed by a zero-dependency Python SQLite WAL kernel, `PreToolUse` runtime hard gates, pluggable harness adapters, anti-loss Watchdog, and ultra-thin Decision Workbench panel.

研发大管家（`v0.5.0`）：让你同时管多个并行任务时，主对话只负责接需求、拍板对齐、派发子代理和说人话汇报，所有重活全部外包执行。底层用 Python 标准库 `sqlite3`（WAL 模式）单一内核 `dev-lead.db` 管住全部活状态与防撞单约束，自动投影只读 `state.md` 供人眼速览，配合跨端生命周期 Hook 与本地决策工作台，无缝抵抗 `/compact`、自动上下文压缩、换窗口与跨客户端接管。

> **在线官网（GitHub Pages）**：[https://rayyyduan.github.io/dev-lead/](https://rayyyduan.github.io/dev-lead/) · **完整产品需求与功能说明书**：[docs/manual/README.md](./docs/manual/README.md) · **本地构建预览**：`python3 scripts/build-site.py --out-dir site/dist`（零外部依赖生成 `index.html` 官网首页 + `docs.html` 6 章说明书阅读器）

## 核心能力全景（v0.5.0）

- **SQLite WAL 单一内核 + 自动无损迁移 + 只读 `state.md` 投影**：
  - 所有实例元信息、归属锁、任务、依赖链、待拍板、稍后处理、待消化追踪、收件箱、会话绑定与毫秒级审计事件统一收敛到 `~/.local/share/dev-lead/dev-lead.db`（WAL 模式 + `busy_timeout` + `0600` 权限）；
  - 从 v0.4.0 升级零成本：首次启动 Hook 或面板时自动幂等无损迁移旧版散落文件（`state.md`、`.owner`、`.owner.json`、`.snooze.json`、`.pending-ack.json`、`inbox.jsonl`、`events.jsonl`、`.sessions/*`）至 `dev-lead.db`，保留原始文件不删；
  - 每次通过 `core/cli.py` 或 Hook 写入后，自动原子投影带只读标记的 `<name>/state.md`（供人类速览和低 Token 恢复）并推进单文件信号 `.rev`；`preferences.md` 和 `reports/*.md` 继续保持纯 Markdown，可随时自由阅读或手改 `preferences.md`。
- **`PreToolUse` 四类硬闸门 + 活跃 `UNIQUE(ext_ref)` 事务防撞单**：
  - 数据库部分唯一索引 `UNIQUE(ext_ref) WHERE status = 'active'` 在事务层防止两个大管家同时接手同一个外部单号（如 `#1042`、`PROJ-123`），外部工单支持通过 `python3 core/cli.py intake` 幂等入库、`handoff` 显式移交；
  - `core/gate.py` 在工具执行前同步拦截 4 类越界行为：旧会话失权写入（`owner_mismatch`）、直接改写 `dev-lead.db` 或只读投影 `state.md`（`readonly_projection`）、跨大管家目录越界读写（`cross_lead_boundary`，总管仅允许只读其他管家的 `reports/*.summary.md`）、以及重复派发已被其他管家活跃持有的外部单号（`ext_ref_collision`，直接提示 `handoff` 命令）。
- **插件化多 Harness 一套工作流（Antigravity · Claude Code · Codex · Cursor）**：
  - 多端协议适配独立抽入 `plugins/harnesses/` 插件注册表，四端共用同一份 `dev-lead.db` 与 `reports/*.summary.md`，随时可在任意客户端接管同一实例；
  - `./install.sh`（默认 `--harness auto`）自动检测已装客户端并无损注册各端原生 Hook；脱离 Antigravity Desktop 可用 `./scripts/dev-lead-panel.sh --open` 打开浏览器决策面板，拍板结果原子写入 SQLite `inbox`（支持可选非阻塞 CLI 唤醒），下轮自动注入对应大管家；
  - 非 Antigravity 客户端不支持 KaTeX `\color` 与 `user_markdown` 卡片时，Hook 自动把 `cat-latex` 降级为纯 Markdown `cat-plain`（也可在 `preferences.md` 或 `DEV_LEAD_STYLE` 设为 `minimal`）。
- **极薄 Node Sidecar 网关 + 模块化「决策信 + 专注队列」工作台（零 npm 依赖）**：
  - 后端瘦身为纯 HTTP/SSE 网关（经 `core/cli.py` 读写快照、仅监听 `.rev` 与 `preferences.md` 零回声、经 `update.sh --json` 复用安全更新护栏且禁止独立模式自杀退出）；前端拆为 10 份独立 CSS 与 16 份原生 ESM；
  - **宽屏三栏联动 + 窄屏精简交互**：超宽屏（`≥ 1180px`）左侧常驻 Queue Rail、中央决策主舞台、右侧 Quick Look 三栏联动；中宽屏（`900–1179px`）打开预览时自动折叠左侧队列；窄侧栏（`< 900px`）切为顶部精简队列条，Quick Look 覆盖层保持底部回复区常驻固定；
  - **可视化缩略图证据卡 + 一键「直接发」+ 5 秒真撤销**：截图直接出缩略图，支持 HTTP `Range 206` 录屏倍速拖动、多图切换、Markdown 详报实时热刷新（路径白名单 + `realpath` 防逃逸 + `nosniff` + SVG `sandbox` CSP）；`★` 推荐项一键「直接发」，5 秒内点撤销或按 `Z` 零副作用收回（关页由 `pagehide` + `keepalive` 刷出防丢单），待消化状态持久化在数据库并自动核销；
  - **在途总览（快捷键 `O`）与深浅双主题**：展示各实例职责、工作目录、监听项、**Watchdog 5 态健康徽章**、**Harness 徽章**、`[总管]` 标识、最新 ≤ 4 条简报以及可折叠审计流转记录；Antigravity 内跟随宿主主题，独立浏览器支持 `?theme=dark|light|system` 与菜单切换。
- **防丢任务 Watchdog、零 Token 路由与总管模式（L1 → L2 → L3）**：
  - `core/watchdog.py` 统一驱动面板与 Hook 三方对账，实时标出 `active`、`ready_to_collect`（待收菜）、`stalled`（疑似停滞，默认阈值 25 分钟）、`blocked`（等前置）与 `next_ready`（可启动）；
  - 新窗口发 `/dev-lead` 或 `/dev-lead <自然语言任务>` 按适用仓库与关键词零 Token 自动推荐最匹配大管家；多仓库协作可用 `/dev-lead --role meta director` 开总管，经 `python3 core/cli.py dispatch` 原子派单到目标大管家 `inbox` 并记录审计事件。
- **安全快进更新、自动会话名牌与抗压缩提醒**：
  - `./update.sh` 与面板菜单共享四重安全护栏（受控主分支、干净工作区、`git merge --ff-only`、插件漂移自愈），支持 `notify` / `auto` / `off` 三模式；
  - 首次初始化或换窗接管时自动引导会话名牌 `🐱 <name>`，按真实 DB 状态确认不反复打扰；上下文达到阈值（默认 `150k tokens`）时零开销提醒 `/compact`。

## 快速安装

要求：`python3`（3.12+，仅用标准库含 `sqlite3`）、`node`（Node 20+；在 Antigravity Desktop 中自动复用宿主内置 Node，零 npm 依赖）。支持 macOS 与 Linux。

```bash
git clone https://github.com/rayyyduan/dev-lead.git
cd dev-lead
./install.sh
```

常用安装选项：
- `./install.sh --harness auto`（默认）：始终安装 Antigravity + `~/.agents/skills/dev-lead`，并自动检测已存在的 `~/.claude`、`~/.cursor`、`~/.codex` 无损注册各端 Hook 与 Skill 软链
- `./install.sh --harness antigravity,claude,cursor,codex`（或 `--harness all`）：显式指定要安装的 Harness 列表
- `./install.sh --all-clients`：强制为全部受支持客户端（含 `~/.codebuddy` Skill 软链）创建配置，即使对应目录尚未存在
- `./install.sh --link-plugin`：以软链方式安装 Sidecar 插件，适合本地开发实时生效（默认复制安装，拉取代码后可用 `./update.sh --force-sync` 或重跑 `./install.sh` 同步）

| 组件 | 安装位置 |
|---|---|
| 规范 Skill | `~/.agents/skills/dev-lead`（软链至仓库 `skills/dev-lead`，并按需软链至已选客户端） |
| Antigravity Hook | `~/.gemini/config/hooks.json`（仅写入 `"dev-lead"` 键：`PreInvocation` / `PreToolUse`） |
| Claude Code Hook | `~/.claude/settings.json`（无损追加 `UserPromptSubmit` / `SessionStart[compact]` / `PreToolUse`，附 `--harness claude`） |
| Cursor Hook | `~/.cursor/hooks.json`（无损追加 `beforeSubmitPrompt` / `preToolUse`，附 `--harness cursor`） |
| Codex Hook | `~/.codex/hooks.json`（仅写入 `"dev-lead"` 键：`UserPromptSubmit` / `SessionStart[compact]` / `PreToolUse`，附 `--harness codex`） |
| Antigravity Sidecar 插件 | `~/.gemini/config/plugins/dev-lead-panel/`（选择 Antigravity 时安装） |
| 安装元信息 | `~/.local/share/dev-lead/.install-meta.json`（`0600`，供 `./update.sh` 与面板热更新使用） |

## 命令速查

### 1. 对话内常用指令

| 命令 | 说明 |
|---|---|
| `/dev-lead <slug>` | 启动或接管指定英文短名实例（如 `/dev-lead daily-bugs`） |
| `/dev-lead --name <中文名>` | 首次创建中文/非 ASCII 实例（如 `/dev-lead --name 支付重构`；已存在时可直接 `/dev-lead 支付重构` 接管） |
| `/dev-lead --role meta <名称>` | 创建 L1 总管实例（如 `/dev-lead --role meta director`），统筹多个领域大管家 |
| `/dev-lead` | 当前会话已绑定时原地恢复；未绑定时基于 SQLite 内核零 Token 路由推荐或列出实例供选择 |
| `/dev-lead <自然语言任务>` | 未绑定会话中按当前目录与关键词自动匹配推荐对应的领域大管家 |

### 2. 内核 CLI、独立面板与更新器

```bash
# 独立浏览器启动决策工作台（适用于 Claude Code / Cursor / Codex / CLI）
./scripts/dev-lead-panel.sh --open                # 前台启动并自动打开浏览器
./scripts/dev-lead-panel.sh --background --open   # 后台守护启动并打开浏览器
./scripts/dev-lead-panel.sh --port 4310 --print-url

# 检查更新 / 安全快进更新并同步插件
./update.sh --check               # 只读检查远程新版本与本地插件漂移（可加 --json）
./update.sh                       # 仅在干净主分支执行 merge --ff-only 并按原安装选项同步插件
./update.sh --force-sync          # 不拉取远程，直接重新同步本地插件副本

# SQLite 内核唯一写入口 CLI（core/cli.py，纯标准库 JSON 输出）
python3 core/cli.py migrate                                          # 幂等无损迁移 v0.4.0 老数据
python3 core/cli.py instance list                                    # 查看全部实例与归属信息
python3 core/cli.py intake --ext-ref "#1042" --title "修复登录 401" --cwd /path/to/repo
python3 core/cli.py handoff --ext-ref "#1042" --from frontend --to backend --note "后端鉴权问题"
python3 core/cli.py dispatch --from director --to auth-lead --title "修复 OAuth 回调超时" --task-id T12 --depends-on T11
python3 core/cli.py events list --lead auth-lead --limit 20
```

### 3. 决策面板双入口与快捷键

- **Antigravity 侧边栏（默认聚焦当前实例）**：侧边栏点 `+` 选择 **Dev Lead Panel**，或在对话中点 `[Dev Lead](sidecar://dev-lead-panel/panel/)`。
- **独立浏览器工作台（默认聚合全部实例，宽屏三栏联动）**：执行 `./scripts/dev-lead-panel.sh --open`，或直接打开 `~/.local/share/dev-lead/.panel-url` 中记录的本机 URL（首次访问自动写入 `HttpOnly; SameSite=Strict` Cookie 并 `302` 清理地址栏 Token；支持附加 `?theme=dark` / `?theme=light`）。

焦点不在输入框内时生效：

| 快捷键 | 动作 |
|---|---|
| `J` / `K` | 下一条 / 上一条待拍板 |
| `1` / `2` / `3` | 选中或取消对应选项 |
| `Enter` | 发送决定（输入框内 `Shift+Enter` 换行，带中文 IME 选词守卫） |
| `E` | 预览详报（若无详报则打开首条证据） |
| `R` | 预览录屏（无录屏时回退截图） |
| `Space` / `←` / `→` | 录屏预览时播放暂停与快退/快进 5 秒；多图预览时 `←` / `→` 切图 |
| `O` | 切换「待拍板」/「在途总览」 |
| `Z` | 5 秒内撤销最近一次发送 |
| `Esc` | 依次关闭弹窗 → 关闭 Quick Look 预览 → 退出在途总览（输入框内优先退出焦态） |

## 状态目录与环境变量

所有持久状态均保存在 `~/.local/share/dev-lead/`（核心数据单库事务管理，敏感文件默认 `0600` 权限）：

```text
~/.local/share/dev-lead/
├── dev-lead.db                 # SQLite WAL 单一内核数据库（实例/归属/任务/待拍板/收件箱/审计/会话绑定，0600）
├── .rev                        # 单文件变更信号（内核写事务提交后原子递增，供面板 80ms 防抖推送 SSE）
├── preferences.md              # 全局长期偏好、回复风格、自动更新策略与红线（纯 Markdown，可自由手改）
├── .install-meta.json          # 安装来源仓库、Harness 与安装选项（0600）
├── .update-check.json          # 更新检查节流缓存（12 小时默认节流，0600）
├── .panel-url                  # 面板运行时自动写入的带 token 本机地址（0600）
└── <name>/
    ├── state.md                # 单向只读 Markdown 投影（含 readonly 标记，由 dev-lead.db 自动刷新）
    └── reports/
        ├── <id>.md             # 子代理完整调查/验证报告（纯 Markdown）
        └── <id>.summary.md     # ≤ 8 行简短结论（主对话只读此文件）
```

常用环境变量（均为可选覆写）：

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `DEV_LEAD_HOME` | `~/.local/share/dev-lead` | 自定义状态数据根目录 |
| `DEV_LEAD_STYLE` | 读取 `preferences.md` | 覆写回复风格（`cat-latex` / `cat-plain` / `minimal`） |
| `DEV_LEAD_TOKEN_WARN` | `150000` | 上下文压缩提醒阈值（tokens） |
| `DEV_LEAD_STALL_MINUTES` | `25` | Watchdog 与 Hook 判定在途任务疑似停滞的分钟阈值 |
| `DEV_LEAD_AUTO_UPDATE` | 读取 `preferences.md`（默认 `notify`） | 自动更新策略（`notify` / `auto` / `off`） |
| `DEV_LEAD_UPDATE_BRANCH` | `main` / `master` | 覆写允许自动快进更新的分支名 |
| `DEV_LEAD_HARNESS` | `auto` | `install.sh` 默认安装的 Harness 列表 |
| `DEV_LEAD_PANEL_PORT` | `0`（随机空闲端口） | `scripts/dev-lead-panel.sh` 监听的 `127.0.0.1` 端口 |
| `ANTIGRAVITY_CONFIG_DIR` | `~/.gemini/config` | 自定义 Antigravity 全局配置目录 |
| `DEV_LEAD_SKILL_DIR` | `~/.agents/skills/dev-lead` | 自定义主 Skill 软链目标路径 |

> 面板多端投递高级选项（如 `DEV_LEAD_INBOX_FALLBACK`、`DEV_LEAD_CLAUDE_CLI_DISPATCH`、`DEV_LEAD_CODEX_CLI_DISPATCH`）与完整 HTTP 接口详见 [plugins/dev-lead-panel/README.md](./plugins/dev-lead-panel/README.md)。

## 仓库目录结构

详细分层架构、跨端数据流与设计权衡见 [docs/architecture.md](./docs/architecture.md)。

```text
dev-lead/
├── install.sh                                  # 一键幂等安装（--harness auto|... / --all-clients / --link-plugin）
├── update.sh                                   # 安全快进更新器（--check / --json / --force-sync / --remote）
├── uninstall.sh                                # 干净卸载全端 Hook/Skill/插件（完整保留状态数据）
├── CONTRIBUTING.md                             # 贡献指南、Conventional Commits、分支与发版规范
├── .dev-lead.md                                # 项目级协作红线与一键验证清单
├── core/                                       # Layer 1 SQLite WAL 单一领域内核（Python 3.12 标准库，16 模块）
│   ├── schema.py                               # 7 表 DDL、WAL 连接、事务与 .rev 变更信号
│   ├── store.py / store_decisions.py / store_comms.py  # 实例/任务/拍板/收件箱/审计原子读写
│   ├── projection.py                           # 单向只读 <name>/state.md 原子投影
│   ├── migration.py / legacy_parser.py         # v0.4.0 散落文件幂等无损迁移器
│   ├── gate.py                                 # PreToolUse 四类运行时硬闸门
│   ├── watchdog.py                             # 唯一的 5 态任务健康评估引擎
│   ├── router.py / directory.py                # 零 Token 路由、intake、handoff、总管 dispatch 与名录
│   ├── snapshots.py                            # 纯只读 /api/decisions 与 /api/overview 快照构建器
│   └── cli.py / cli_handlers.py / utils.py     # 统一 JSON RPC / CLI 写入口
├── hooks/                                      # Layer 2 极薄生命周期 Hook
│   ├── dev-lead-hook.py                        # Hook 主入口（Fail-Open + 委托 core/gate 硬拦截）
│   └── messages.py                             # 恢复锚点、多端降级与提示文案拼装
├── plugins/
│   ├── harnesses/                              # 插件化多端适配器（base / registry / antigravity / claude / codex / cursor）
│   └── dev-lead-panel/                         # 决策工作台 Sidecar / 独立 Web UI 插件（零 npm 依赖）
│       ├── plugin.json
│       ├── README.md                           # 面板交互、双主题、多端投递、API 与环境变量文档
│       ├── assets/logo.svg
│       └── sidecars/panel/
│           ├── sidecar.json                    # has_web_ui + SIDECAR_UI_ENTRYPOINT_AUX_PANE
│           ├── package.json
│           ├── server.mjs                      # 极薄组合根、启动迁移与托管更新调度器
│           ├── lib/
│           │   ├── http/                       # router, api-handlers, update-handlers, security, sse, preload
│           │   └── infra/                      # kernel-client, rev-watcher, transport, agentapi, updater-bridge, runtime-utils
│           ├── index.html                      # 宽屏三栏工作台 + 窄屏队列条 + 在途总览视图
│           ├── styles/                         # 10 份模块化深浅双主题与响应式 CSS
│           ├── app.js                          # 前端主控制器
│           └── client/                         # 16 份原生浏览器 ESM（store, api, format, markdown, quicklook, render-*, ...）
├── docs/
│   ├── adr/                                    # 极简架构决策记录（ADR-0001..0003）
│   ├── architecture.md                         # 分层架构、SQLite 内核、硬闸门与多端网关说明
│   └── manual/                                 # 完整产品需求与功能说明书（README.md + 01–06 章节，官网唯一源）
├── site/src/                                   # 双页静态官网源码（landing.{html,css,js} / docs.{html,css,js} / shared.css）
├── skills/dev-lead/SKILL.md                    # /dev-lead 大管家规范（含 Hook 恢复锚点 SSOT 与多端映射）
├── scripts/
│   ├── dev-lead-panel.sh                       # 独立浏览器决策面板启动器（无 Antigravity Desktop 依赖）
│   ├── build-site.py                           # 纯 Python 标准库双页官网编译器（输出 index.html + docs.html + .nojekyll）
│   └── check-standards.py                      # 零依赖规范校验器（+ standards_git.py / standards_repo.py，0 历史豁免）
├── .githooks/                                  # 本地 Git Hooks（commit-msg / pre-commit / pre-push）
├── .github/
│   ├── pull_request_template.md                # PR 规范与验证级别自查模板
│   └── workflows/
│       ├── ci.yml                              # GitHub Actions 自动化验证（规范 + 语法 + 官网烟雾 + 全量测试）
│       └── pages.yml                           # GitHub Pages 自动编译并发布双页官网与说明书站
└── tests/
    ├── test_core_kernel.py                     # SQLite 内核、迁移、防撞单、4 类硬闸门、Watchdog 与快照单测
    ├── test_dev_lead_hook.py                   # Hook 恢复、SSOT、风格预设、对账提醒与自动名牌测试
    ├── test_harness_adapters.py                # 插件化四端适配器归一化、注册表与增量 transcript 扫描测试
    ├── test_registry.py                        # 零 Token 路由、名录与总管派单 CLI 测试
    ├── test_sidecar_and_install.py             # Sidecar 兼容接口、安全加固与多端安装/卸载沙盒测试
    ├── test_site_builder.py                    # 双页官网编译器（渲染/XSS/锚点/搜索索引/版本 SSOT/文案规则）单测
    ├── test_standards.py                       # 工程规范校验器单测（提交/分支/版本/SSOT/零豁免 500 行上限）
    ├── test_panel.mjs                          # 极薄 Node 网关、自动迁移、.rev 监听、白名单与模块化资源测试
    ├── test_harness_transport.mjs              # 多端异步非阻塞投递与降级集成测试
    ├── test_updater.mjs                        # updater-bridge 委托 update.sh 与独立模式禁自杀测试
    └── test_frontend.mjs                       # 前端纯模块单测（XSS 防护、主题、Scope、在途健康与撤销状态机）
```

## 工程纪律与本地验证

本仓库采用零依赖、机器可执行的工程纪律（全仓源码单文件严格 ≤ 500 行，零历史豁免）。参与开发或发版前请查阅 [CONTRIBUTING.md](./CONTRIBUTING.md) 与 [.dev-lead.md](./.dev-lead.md)，并启用仓库自带 Git Hooks：

```bash
# 1. 启用本地 Git Hooks（暂存卫生 + 提交格式 + 推送前分支/版本/SSOT/行数校验 + 保护主干）
git config core.hooksPath .githooks

# 2. 运行仓库规范与一致性校验（分支名 + 三处版本 + SKILL/Hook SSOT + 500 行上限）
python3 scripts/check-standards.py --all --tag v0.5.0

# 3. 检查全部 7 份 Shell 脚本语法与 3 份 JSON 清单
bash -n install.sh uninstall.sh update.sh scripts/dev-lead-panel.sh .githooks/pre-commit .githooks/commit-msg .githooks/pre-push
python3 -m json.tool plugins/dev-lead-panel/plugin.json >/dev/null
python3 -m json.tool plugins/dev-lead-panel/sidecars/panel/sidecar.json >/dev/null
python3 -m json.tool plugins/dev-lead-panel/sidecars/panel/package.json >/dev/null

# 4. 官网双页构建烟雾检查
python3 scripts/build-site.py --out-dir site/dist

# 5. 运行全量测试（Python 标准库 unittest + Node 原生 test）
python3 -m unittest discover -s tests -v
node --test tests/*.mjs
```

## 卸载

```bash
./uninstall.sh
```

`uninstall.sh` 仅移除 `dev-lead` 的 Skill 软链、各端配置中的 `dev-lead` Hook 条目与 `dev-lead-panel` 插件，**完整保留** `~/.local/share/dev-lead/` 下的 `dev-lead.db`、偏好文件、简报与全部历史数据，以及用户原有的其他 Hook 和插件配置。

## License

[MIT](./LICENSE)
