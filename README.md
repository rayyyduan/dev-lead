# dev-lead

Multi-harness Dev Lead workflow (Antigravity, Claude Code, Codex, Cursor), compaction-resilient lifecycle hooks, anti-loss Watchdog, progressive registry with Meta-Lead routing, and zero-dependency Decision Workbench panel.

研发大管家（`v0.4.0`）：让你同时管多个并行任务时，主对话只负责接需求、拍板对齐、派发子代理和说人话汇报，所有重活全部外包执行；底层用 `~/.local/share/dev-lead/` 纯 Markdown 活状态、跨端生命周期 Hook 与独立决策工作台，无缝抵抗 `/compact`、自动上下文压缩、换窗口与跨客户端接管。

> **在线官网（GitHub Pages）**：[https://rayyyduan.github.io/dev-lead/](https://rayyyduan.github.io/dev-lead/) · **完整产品需求与功能说明书**：[docs/manual/README.md](./docs/manual/README.md) · **本地构建预览**：`python3 scripts/build-site.py`（从 `docs/manual/` 自动编译单文件 `site/dist/index.html`，零外部依赖）

## 核心能力全景（v0.4.0）

- **多 Harness 一套工作流（Antigravity · Claude Code · Codex · Cursor）**：
  - 四端共用同一份 `~/.local/share/dev-lead/` 活状态、`reports/*.summary.md` 与 `inbox.jsonl`，可随时在任意客户端接管同一个大管家实例；
  - `./install.sh`（默认 `--harness auto`）自动检测已装客户端并无损注册各端原生 Hook；跨端接管时通过 `.owner` + `.owner.json` 归属锁自动拦截旧窗口写操作，防止双写冲突；
  - 脱离 Antigravity Desktop 也能用独立启动器 `./scripts/dev-lead-panel.sh --open` 打开浏览器决策面板，拍板结果经 `inbox.jsonl`（或可选 CLI 恢复投递）在下一轮自动注入对应大管家；
  - 非 Antigravity 客户端不支持 KaTeX `\color` 与 `user_markdown` 卡片时，Hook 自动把 `cat-latex` 降级为纯 Markdown `cat-plain`（也可在 `preferences.md` 或 `DEV_LEAD_STYLE` 统一设为 `minimal` 无猫语极简风）。
- **重构后的「决策信 + 专注队列」工作台（零 npm 依赖）**：
  - **宽屏三栏联动 + 窄屏精简交互**：超宽屏（`≥ 1180px`）左侧常驻 Queue Rail、中央决策主舞台、右侧 Quick Look 三栏联动；中宽屏（`900–1179px`）打开预览时自动折叠左侧队列保持舒适双栏；窄侧栏（`< 900px`）切为顶部精简队列条（进度条 + 下拉快跳），Quick Look 覆盖层保持底部回复区常驻固定；
  - **可视化缩略图证据卡**：截图直接显示缩略图，录屏 / 详报 / 外链一目了然，一键右侧/浮层预览（支持 HTTP `Range 206` 视频拖动倍速、多图左右切换、Markdown 详报实时热刷新，且全部受路径白名单 + `realpath` 防逃逸 + `nosniff` + SVG `sandbox` CSP 保护）；
  - **推荐项一键「直接发」+ 5 秒真撤销**：垂直选项行清晰易扫，带 `★` 推荐项可直接点「直接发」；发送后 150ms 丝滑切下一条，真正投递延迟 5 秒，期间一键或按 `Z` 零副作用撤销（关闭页面由 `pagehide` + `keepalive` 自动刷出防丢单）；投递后持久化 `.pending-ack.json` 跨刷新追踪消化进度，卡住时可一键「放回队列」；
  - **升级版「在途总览」（快捷键 `O`）**：顶栏 `待拍板 / 在途` 分段切换，展示各实例工作目录、监听项、在途任务 **Watchdog 健康徽章**、**Harness 徽章**（`Claude` / `Codex` / `Cursor`）与 `[总管]` 标识、最新 ≤ 4 条简报（直连 Quick Look 详报）以及可折叠的「最近流转记录」（审计事件）；
  - **深浅色双主题**：Antigravity 内 100% 跟随宿主主题；独立浏览器支持 `?theme=dark|light|system` 参数，也可在左上角菜单循环切换「跟随系统 / 深色 / 浅色」。
- **防丢任务机制（Watchdog + 事件审计 + 三方对账）**：
  - **Watchdog 5 态健康评估**：自动比对 `state.md` 的 `## 进行中` 与磁盘 `reports/*.summary.md`、前置依赖与耗时，实时标出 `active`（正常）、`ready_to_collect`（待收菜，可一键看简报）、`stalled`（疑似停滞）、`blocked`（等待前置）与 `next_ready`（前置已清、可启动）；
  - **`started:` 停滞检测 & `after:` 依赖链**：派发任务可附带 `` `started:YYYY-MM-DD HH:MM` ``（未标时回退 `state.md` 修改时间，默认停滞阈值 25 分钟，可由 `DEV_LEAD_STALL_MINUTES` 调整）与 `` `after:T1, T2` `` / `` `blocked-by:T1` `` 前置依赖；
  - **`events.jsonl` 不可变事件底账**：每实例独立追加写入 0600 权限审计日志，完整记录已拍板、已延后、放回队列与总管派单等关键流转；
  - **Hook 三方对账提醒**：压缩恢复、换窗接管或静默唤醒时自动巡检 `state.md` ↔ `reports/*.summary.md` ↔ 耗时，发现简报已落盘或疑似停滞即注入 `[任务对账告警]` / `[dev-lead 待收菜提醒]`，要求先核收再派新活。
- **渐进式职责注册表与总管模式（L1 → L2 → L3）**：
  - **零 Token 自动路由与防串台**：在各实例 `state.md` 顶部写清 `负责范围：`、`适用仓库：` 与 `关键词：`，Hook 自动派生轻索引 `registry.json`（0600，`state.md` 始终是唯一事实源）；新窗口发 `/dev-lead` 或 `/dev-lead <自然语言任务>` 时按目录和关键词直接推荐最匹配的大管家，活跃实例恢复时仅附带其他大管家的 1 行极简名录，绝不跨实例通读完整 `state.md`；
  - **总管模式（`--role meta`）**：面向多仓库、多领域并行协作，用 `/dev-lead --role meta director`（或在 `state.md` 顶部写 `角色：meta`）创建总管（L1），聚合全局领域大管家（L2）健康名录，并通过 `python3 hooks/registry.py dispatch` 把拆解后的子任务原子派单到目标领域大管家的 `inbox.jsonl`（同步记入 `events.jsonl`），由 L2 驱动 L3 执行子代理。
- **自动更新与自动会话名牌**：
  - **安全快进更新（`./update.sh` + 面板一键热更新）**：安装时自动记录 `.install-meta.json`，支持 `notify`（默认仅提示）/ `auto`（空闲时静默更新并重启）/ `off`（关闭）三种模式（可在 `preferences.md` 写 `自动更新：notify | auto | off` 或用 `DEV_LEAD_AUTO_UPDATE` 覆写）；仅在干净受控主分支执行 `git merge --ff-only` 并自动同步插件，绝不强拉或覆盖本地修改；面板左上角菜单带红点提示并支持一键更新与自动热重载；
  - **自动会话名牌**：首次初始化或换窗接管时自动将会话命名为 `🐱 <name>`（跟随自定义前缀 emoji，`minimal` 风格用 `[dev-lead] <name>`），同一会话仅提示一次。
- **抗压缩与上下文水位提醒**：单周期上下文达到阈值（默认 `150k tokens`，可通过 `DEV_LEAD_TOKEN_WARN` 调整）时零模型开销提醒 `/compact`；压缩后自动从 `SKILL.md` 单一数据源注入恢复锚点与活状态。

## 快速安装

要求：`python3`（3.12+，仅用标准库）、`node`（Node 20+；在 Antigravity Desktop 中自动复用宿主内置 Node，零 npm 依赖）。支持 macOS 与 Linux。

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
| `/dev-lead` | 当前会话已绑定时原地恢复；未绑定时基于 `registry.json` 零 Token 路由推荐或列出实例供选择 |
| `/dev-lead <自然语言任务>` | 未绑定会话中按当前目录与关键词自动匹配推荐对应的领域大管家 |

### 2. 独立面板、更新与总管派单 CLI

```bash
# 独立浏览器启动决策工作台（适用于 Claude Code / Cursor / Codex / CLI）
./scripts/dev-lead-panel.sh --open                # 前台启动并自动打开浏览器
./scripts/dev-lead-panel.sh --background --open   # 后台守护启动并打开浏览器
./scripts/dev-lead-panel.sh --port 4310 --print-url

# 检查更新 / 安全快进更新并同步插件
./update.sh --check               # 只读检查远程新版本与本地插件漂移（可加 --json）
./update.sh                       # 仅在干净主分支执行 merge --ff-only 并按原安装选项同步插件
./update.sh --force-sync          # 不拉取远程，直接重新同步本地插件副本

# 渐进式注册表查询、路由与总管跨端派单 CLI
python3 hooks/registry.py list
python3 hooks/registry.py route --cwd /path/to/repo --query "排查登录 401 报错"
python3 hooks/registry.py dispatch --to auth-lead --from director --task T12 --depends-on T11 --message "[总管派单] 修复 OAuth 回调超时"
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

所有持久状态均保存在 `~/.local/share/dev-lead/`（纯 Markdown 随时可读可手改，元信息与审计日志默认 `0600` 权限）：

```text
~/.local/share/dev-lead/
├── preferences.md              # 全局长期偏好、回复风格、自动更新策略与红线
├── registry.json               # 渐进式职责注册表轻索引（0600，Hook 自动派生缓存）
├── .install-meta.json          # 安装来源仓库、Harness 与安装选项（0600）
├── .update-check.json          # 更新检查节流缓存（12 小时默认节流，0600）
├── .panel-url                  # 面板运行时自动写入的带 token 本机地址（0600）
├── .snooze.json                # 稍后提醒状态（绝不改写 state.md）
├── .pending-ack.json           # 已发送待大管家消化的决策追踪（自愈核销）
├── .sessions/<harness>/<key>/  # Claude / Codex / Cursor 会话绑定与增量扫描状态
└── <name>/
    ├── state.md                # 角色/专属前缀/职责声明 + 环境与监听 / 待拍板 / 进行中 / 关键决策
    ├── .owner                  # 当前主控会话 ID（1 行兼容格式）
    ├── .owner.json             # 结构化归属元信息（conversationId / harness / cwd / updatedAt）
    ├── inbox.jsonl             # 跨端拍板与总管派单队列（Hook 下轮原子消费并去重）
    ├── events.jsonl            # 只追加不可变事件审计底账（0600）
    └── reports/
        ├── <id>.md             # 子代理完整调查/验证报告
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

详细四层架构、跨端数据流与设计权衡见 [docs/architecture.md](./docs/architecture.md)。

```text
dev-lead/
├── install.sh                                  # 一键幂等安装（--harness auto|... / --all-clients / --link-plugin）
├── update.sh                                   # 安全快进更新器（--check / --json / --force-sync / --remote）
├── uninstall.sh                                # 干净卸载全端 Hook/Skill/插件（完整保留状态数据）
├── CONTRIBUTING.md                             # 贡献指南、Conventional Commits、分支与发版规范
├── .dev-lead.md                                # 项目级协作红线与一键验证清单
├── docs/
│   ├── architecture.md                         # 四层架构、多 Harness 适配器、Watchdog 与更新器设计说明
│   └── manual/                                 # 完整产品需求与功能说明书（README.md + 01–06 章节，官网唯一源）
├── site/src/                                   # 零外部依赖静态官网模板（template.html / styles.css / app.js）
├── skills/dev-lead/SKILL.md                    # /dev-lead 大管家规范（含 Hook 恢复锚点 SSOT 与多端映射）
├── hooks/
│   ├── dev-lead-hook.py                        # 跨端生命周期 Hook（恢复、归属锁、inbox 消费、三方对账、自动名牌）
│   ├── harness_adapters.py                     # Antigravity / Claude / Codex / Cursor 协议适配器与增量日志扫描
│   └── registry.py                             # 渐进式职责注册表、零 Token 路由与总管派单 CLI
├── scripts/
│   ├── dev-lead-panel.sh                       # 独立浏览器决策面板启动器（无 Antigravity Desktop 依赖）
│   ├── build-site.py                           # 纯 Python 标准库 SSOT 说明书官网生成器（输出 site/dist/index.html）
│   └── check-standards.py                      # 零依赖工程规范校验器（提交/分支/三处版本/SSOT 同步）
├── plugins/dev-lead-panel/                     # 决策工作台 Sidecar / 独立 Web UI 插件（零 npm 依赖）
│   ├── plugin.json
│   ├── README.md                               # 面板交互、双主题、多端投递、API 与环境变量文档
│   ├── assets/logo.svg
│   └── sidecars/panel/
│       ├── sidecar.json                        # has_web_ui + SIDECAR_UI_ENTRYPOINT_AUX_PANE
│       ├── package.json
│       ├── server.mjs                          # 组合根、进程生命周期与自动更新调度器
│       ├── parser.mjs                          # 领域解析器兼容导出门面
│       ├── lib/
│       │   ├── domain/                         # parser.mjs, decisions-service.mjs, watchdog.mjs
│       │   ├── infra/                          # fs-store.mjs, watcher.mjs, agentapi.mjs, harness-transport.mjs, audit-log.mjs, updater.mjs
│       │   └── http/                           # security.mjs, router.mjs, sse.mjs, preload.mjs
│       ├── index.html                          # 宽屏三栏工作台 + 窄屏队列条 + 在途总览视图
│       ├── styles.css                          # 深色/浅色双主题与响应式布局样式
│       ├── app.js                              # 前端控制器（主题同步、一键发送、热更新轮询、快捷键）
│       └── client/                             # 原生浏览器 ESM：format.js / store.js / api.js / quicklook.js / renderer.js
├── .githooks/                                  # 本地 Git Hooks（commit-msg / pre-commit / pre-push）
├── .github/
│   ├── pull_request_template.md                # PR 规范与验证级别自查模板
│   └── workflows/
│       ├── ci.yml                              # GitHub Actions 自动化验证（规范 + 语法 + Python/Node 全量测试）
│       └── pages.yml                           # GitHub Pages 自动编译并发布单文件说明书官网
└── tests/
    ├── test_dev_lead_hook.py                   # Hook 恢复、SSOT、风格预设、对账提醒与自动名牌测试
    ├── test_harness_adapters.py                # 四端适配器归一化、响应格式化与增量 transcript 扫描测试
    ├── test_registry.py                        # 渐进式注册表解析、零 Token 路由与总管派单 CLI 测试
    ├── test_sidecar_and_install.py             # Sidecar 兼容接口、安全加固与多端安装/卸载沙盒测试
    ├── test_site_builder.py                    # 静态说明书官网生成器（渲染/XSS/锚点/搜索索引/版本 SSOT）单测
    ├── test_standards.py                       # 工程规范校验器单测（提交、分支、版本号与 SSOT 一致性）
    ├── test_panel.mjs                          # 后端领域、Watcher、Overview、Cookie 换票、Pending-Ack 与白名单测试
    ├── test_harness_transport.mjs              # 多端投递（agentapi / inbox.jsonl / CLI 恢复降级）集成测试
    ├── test_watchdog.mjs                       # Watchdog 5 态健康评估、started:/after: 依赖与审计日志测试
    ├── test_updater.mjs                        # 自动更新策略、快进护栏、本地漂移同步与调度器测试
    └── test_frontend.mjs                       # 前端纯模块单测（XSS 防护、主题、Scope、在途健康与撤销状态机）
```

## 工程纪律与本地验证

本仓库采用零依赖、机器可执行的工程纪律。参与开发或发版前请查阅 [CONTRIBUTING.md](./CONTRIBUTING.md) 与 [.dev-lead.md](./.dev-lead.md)，并启用仓库自带 Git Hooks：

```bash
# 1. 启用本地 Git Hooks（提交格式 + 推送前分支/版本/SSOT 校验 + 保护主干）
git config core.hooksPath .githooks

# 2. 运行仓库规范与一致性校验（分支名 + 三处版本 + SKILL/Hook SSOT 同步）
python3 scripts/check-standards.py --all

# 3. 检查全部 Shell 脚本语法与 JSON 清单
bash -n install.sh uninstall.sh update.sh scripts/dev-lead-panel.sh .githooks/commit-msg .githooks/pre-push
python3 -m json.tool plugins/dev-lead-panel/plugin.json >/dev/null
python3 -m json.tool plugins/dev-lead-panel/sidecars/panel/sidecar.json >/dev/null
python3 -m json.tool plugins/dev-lead-panel/sidecars/panel/package.json >/dev/null

# 4. 运行全量测试（Python 标准库 unittest + Node 原生 test）
python3 -m unittest discover -s tests -v
node --test tests/*.mjs

# 5. 如本机已安装 agy CLI，可严格校验 Sidecar 插件清单
agy plugin validate ./plugins/dev-lead-panel --strict --json
```

## 卸载

```bash
./uninstall.sh
```

`uninstall.sh` 仅移除 `dev-lead` 的 Skill 软链、各端配置中的 `dev-lead` Hook 条目与 `dev-lead-panel` 插件，**完整保留** `~/.local/share/dev-lead/` 下的所有历史状态、简报与审计日志，以及用户原有的其他 Hook 和插件配置。

## License

[MIT](./LICENSE)
