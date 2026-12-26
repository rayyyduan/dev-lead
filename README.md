# dev-lead

Multi-harness Dev Lead workflow (Antigravity, Claude Code, Codex, Cursor, and custom harness plugins) backed by a zero-dependency Python SQLite WAL microkernel, three-layer plugin architecture, multi-machine cloud state sync (`sync.v1`: GitHub / S3 / WebDAV + offline export/import), `PreToolUse` runtime hard gates, anti-loss Watchdog, and ultra-thin Controlled SDUI Decision Workbench panel.

研发大管家（`v0.0.1`）：让你同时管多个并行任务时，主对话专注需求对齐、拍板、轻量速查直办与说人话汇报，高噪音排查、耗时构建测试与正式写码外包给子代理隔离执行。底层采用 **五层工业化 SQLite WAL 控制面**（Schema v5）：硬内核守住 10 态任务、证据验收门禁、单调 `Lease(epoch)` 与双态拍板投递；本机常驻 UDS 服务配合 Go 原生 Hook 消除热路径冷启动；私有协调 Hub 与三级隐私分域支撑跨机协作与手机 4 区决策台 PWA；内置结构化长期记忆与中英文高召回 FTS5 检索（单次召回硬控 ≤ 500 Token），同时保留四维规则分层与微内核插件体系。

> **在线官网（GitHub Pages）**：[https://rayyyduan.github.io/dev-lead/](https://rayyyduan.github.io/dev-lead/) · **完整产品需求与功能说明书**：[docs/manual/README.md](./docs/manual/README.md) · **本地构建预览**：`python3 scripts/build-site.py --out-dir site/dist`（零外部依赖生成 `index.html` 官网首页 + `docs.html` 6 章说明书阅读器）

## 核心能力全景

- **原生客户端扩展全景打通（本地零外依 MCP Server + 专职 Subagents + 会话 PA）**：
  - **本地 stdio MCP Server（`core/mcp_server.py` + `scripts/dev-lead-mcp.sh`）**：纯 Python 标准库实现 JSON-RPC 2.0 over stdio（同时兼容 NDJSON 与 `Content-Length` 帧，支持 `2024-11-05` / `2025-03-26` / `2025-06-18` 协议协商），优先复用常驻 UDS `dev-lead-service`，停服无缝直连 `core/`；暴露 **10 个强 Schema 核心工具**（`devlead_overview`、`devlead_task_capture`、`devlead_task_update`、`devlead_task_complete`、`devlead_decision_open`、`devlead_decision_resolve`、`devlead_run_evidence`、`devlead_memory_search`、`devlead_memory_add`、`devlead_sessions`）与 **2 个原生资源**（`devlead://overview`、`devlead://lead/{lead}/context`）；
  - **统一会话全景 PA（`core/sessions_pa.py` + `core/cli.py session`）**：直连 Antigravity `ConversationService` 与 SQLite `session_bindings` 交叉对齐，按 `running`/`waiting_decision`/`stalled`/`archivable`/`orphan` 5 类归档，支持 ≤2,500 Token 交接胶囊一键 `handoff` 与默认 `dry_run=true` 的 `archive-done`；无 `ANTIGRAVITY_LS_ADDRESS` 时自动降级纯 SQLite 视图并标注 `hostApiAvailable: false`；
  - **2 个开箱即用原生专职 Subagents**：`plugins/dev-lead-panel/agents/devlead_scout.md`（只读检索与根因排查）与 `devlead_reviewer.md`（独立清白视角代码审查与验收复核），内置双文件交付协议与验证级别红线，Antigravity 与 Claude Code（软链至 `~/.claude/agents/`）双端生效。
- **结构化长期记忆与中英文 FTS5 检索（Schema v5，`core/memory.py`）**：
  - 新增 `memories` 表与 `memories_fts` 虚拟表，强制每条记忆携带非空 `source_ref` 溯源，支持 `global`/`project`/`lead` 作用域、有效期过滤与单事务 `supersede_memory` 新旧替代（被替代记忆自动从默认召回退出）；
  - 通过 `search_tokens` 列实现英文标识符拆分 + 中文 CJK bigram 切词与单字回退，配合 BM25 排序与 **≤ 500 Token** 硬预算控制，接入 `context.build` 按需召回与 `core/cli.py memory add|search|supersede|list|distill`；10 万任务与 5 万记忆压测 P95 均低于 100 ms。
- **四维规则分层与实例专属角色（零子进程 worktree 感知）**：
  - **L1 全局（`preferences.md`）→ L2 本机（`local.md`）→ L3 仓库（`.dev-lead.md` + `.dev-lead.local.md`）→ L4 实例（`instances.rules_md`）**：按生效范围与同步边界清晰拆分，后层覆盖前层并按行安全截断；`local.md` 与 `.dev-lead.local.md` 永不云同步，`.dev-lead.local.md` 同时受 `.gitignore` 与暂存门禁保护；
  - **git worktree 自动继承 + 4 键增量同步**：纯文件系统解析 `.git` 与 `commondir`，在子 worktree 自动继承主仓 `.dev-lead.local.md`（并支持子 worktree 局部覆写）；Hook 恢复锚点对 `state.md` 里的 `## 专属角色与规则` 自动去重，普通轮次改哪一层只推哪一层，无变化零注入；
  - **统一覆写与真机护栏**：回复风格与自动更新策略均遵循 `ENV > local.md > preferences.md`；`protected-device-guard` 优先读取 `local.md` 并叠加 `preferences.md`；单实例角色规则通过 `core/cli.py instance upsert --rules / --rules-file` 管理并随 `sync.v1` 双向兼容同步。
- **私有协调 Hub、增量 Outbox 同步与三级隐私分域（`core/hub.py`、`core/outbox_sync.py`、`core/notifications.py`）**：
  - **私有协调服务（零外部依赖、零大模型）**：可在任意个人 VPS / Tailscale / 内网机器运行 `./scripts/dev-lead-hub.sh start`，强制 Bearer Token 常量时间鉴权，以增量事件流（按 `event_id` 幂等）替代全量快照实时协调，支持跨机 `Lease(epoch)` 独占抢占（旧 `epoch` 写操作一律返回 `409 LEASE_EXPIRED`）与高信噪比合并提醒（仅提醒待决定/运行异常/待验收三类，自愈后自动撤回）；
  - **三级隐私分域 + 硬红线脱敏**：按项目/实例配置 `local_only`（永不出机）/ `metadata_only`（仅同步脱敏标题、状态、计数与时间）/ `shared`（便携协作字段）；无论哪个域，源码片段、完整对话 transcript、全量日志、本机绝对路径、`local.md` 与受保护设备 UDID 一律强制拦截绝不出机；
  - 原 `sync.v1`（GitHub / S3 / WebDAV 与 `sync export/import`）完整保留，定位为离线备份与跨机冷迁移工具。
- **手机端 4 区极简决策台 PWA（桌面三栏保持完整兼容）**：
  - 视口 `< 720px` 或访问 `/?view=mobile` 自动进入手机 4 区极简首页（桌面与手机可一键互切，手机端不放聊天写码框），聚焦「待我决定（≥44px 触控选项、推荐项提示、服务端 5 秒撤回与弱网同 `requestId` 幂等重试）」「出现异常」「待我验收（证据级别徽章 + 详报预览）」「折叠全部任务」，支持安装为主屏 PWA（`/manifest.webmanifest`）。
- **多机离线备份与迁移（`sync.v1` 插件体系 + 离线导入导出，默认纯本地零网络）**：
  - **内核独占写权 + 便携快照信封 v1**：未配置云同步时零网络请求；导出携带 `preferences`、`instances`（含 `rules_md`，兼容旧版快照不误擦本机规则）、`tasks`、`decisions`、`inbox` 与 90 天墓碑，彻底剥离 `local.md` / `.dev-lead.local.md`、本机路径（`workspace`/`owner_cwd`/绝对 `summary_path`）、会话归属（`owner_*`/`session_bindings`/`monitors_json`）、`agent_id`/`pending_ack` 与插件运行态；信封自带 `contentSha256` 校验与 `minReaderEnvelopeVersion` Fail-Closed 前向安全守卫；
  - **无损确定性合并 + 防复活 + CAS 并发重试**：删除操作同事务写 90 天墓碑防多机复活；并发新增相同 `ext_ref` 活跃任务自动按规则去重并记录冲突，避免触发 `UNIQUE(ext_ref)` 报错；`preferences.md` 三方比对分叉时保留较新版并将被覆盖全文备份为 `preferences.conflict-<ts>.md`；写库前自动经 `conn.backup()` 生成 `0600` 热备 `dev-lead.db.bak-pre-sync`；推送遇版本冲突自动 `fetch → 合并 → 重试 put`（最多 3 次）；
  - **内置 3 个零依赖云同步后端 + 凭据绝不落盘**：自带 **GitHub**（Contents API Token 或本机 `gh` CLI 自动回退，公开库显式警告）、**S3 兼容存储**（纯标准库 AWS SigV4，兼容 AWS S3 / Cloudflare R2 / MinIO / 阿里云 OSS / 腾讯云 COS / Backblaze B2）、**WebDAV**（兼容坚果云 / Nextcloud / 群晖，支持 Bearer / Basic 与自动 `MKCOL` 建目录）；`sync configure` 硬拦截敏感键拒写明文配置、默认强制 HTTPS、报错自动 `[已脱敏]`；支持 `sync export/import` 离线迁移与面板在途总览 `cloud-sync` 卡片一键「**立即同步**」。
- **微内核插件架构（新增功能 = 新增插件）**：
  - **Schema v5 隔离演进与双向兼容**：在 `dev-lead.db` 维护核心 7 表、硬内核 5 表（`task_runs`/`evidences`/`leases`/`decision_deliveries`/`outbox_events`）、记忆表与 FTS5 索引（`memories`/`memories_fts`）以及 4 张插件隔离表（`plugins`/`plugin_kv`/`plugin_ui_state`/`plugin_cursors`）；旧库升级前经 `conn.backup()` 自动生成 `0600` 热备 `dev-lead.db.bak-v<old>`，`MIN_READER_SCHEMA_VERSION = 1` 允许兼容旧内核安全读写核心表，卸载 `--purge-data` 零残留且永不动核心账本；
  - **三层发现与安全隔离**：按 `plugins/builtin/` → `$DEV_LEAD_HOME/plugins/` → `<workspace>/.dev-lead/plugins/` 发现，保护 `builtin.*` 禁外部覆写；工作区可执行插件默认 `untrusted`，须执行 `plugin trust` 锁 SHA-256 指纹且改动即失效；支持 `declarative`（< 2ms）、`inproc_python`（只读门面零裸连接）、`subprocess_stdio`（敏感环境变量剥离 + 1 MiB / `sync.v1` 4 MiB 输出上限）三态执行与单事务声明式 `effects` 原子落盘；
  - **内置 12 个插件开箱即用 + 私有插件示范模板**：4 个客户端 Harness 插件（`harness-antigravity` / `harness-claude` / `harness-codex` / `harness-cursor`，清零 6 处客户端硬编码）+ 3 个云端同步插件（`sync-github` / `sync-s3` / `sync-webdav`）+ `git-safety-gate`（拦截 `git push --force/-f`、`git reset --hard` 与写 `.env`）+ `protected-device-guard`（`fail_closed` 真机操作硬拦截）+ `github-intake`（经 `gh` 拉取 Issue 防撞单入库与滞留 PR 巡检）+ `webhook-notifier`（游标异步推飞书/Slack/通用 Webhook）+ `repo-health-patrol`（大文件/套话/孤儿分支巡检），另附 `plugins/examples/local-daily-brief/` 私有开发模板。
- **SQLite WAL 单一内核 + 只读 `state.md` 投影**：
  - 所有实例元信息、归属锁、任务、依赖链、待拍板、稍后处理、待消化追踪、收件箱、会话绑定与毫秒级审计事件统一收敛到 `~/.local/share/dev-lead/dev-lead.db`（WAL 模式 + `busy_timeout` + `0600` 权限）；
  - 每次通过 `core/cli.py` 或 Hook 写入后，自动原子投影带只读标记的 `<name>/state.md`（供人眼速览与低 Token 恢复）并推进单文件信号 `.rev`；`preferences.md` 与 `reports/*.md` 继续保持纯 Markdown，可随时自由阅读或手改 `preferences.md`。
- **`PreToolUse` 内核 4 红线 + 插件安全闸门 + 活跃 `UNIQUE(ext_ref)` 防撞单**：
  - Antigravity / Claude Code / Codex 的 `PreToolUse` matcher 精确收敛到写文件、Shell 执行与子代理派发/管理工具，高频只读与 UI 工具（`read_file`、`view_file`、`grep_search`、`list_dir`、`update_focus`、`Read`、`Grep`、`Glob` 等）零同步 Hook 冷启开销；`core/gate.py` 始终保留完整 4 条内核硬红线（`owner_mismatch`、`readonly_projection`、`cross_lead_boundary`、`ext_ref_collision`），任何插件无权改判 `ALLOW`；内核放行后先在内存跑 `pre_tool_filter` 零加载预筛，再执行已启用的插件安全闸门；
  - 分级熔断保护：`fail_open` 插件连续失败 3 次自动熔断 10 分钟（指数退避上限 60 分钟）并在面板顶栏亮起提醒胶囊；`fail_closed` 高敏安全闸门永不自动熔断绕过，异常直接拦截并给出 `plugin disable` 逃生命令。
- **极薄 Node Sidecar 网关 + 4 槽位受控 SDUI 决策工作台（零 npm 依赖）**：
  - 后端为纯 HTTP/SSE 网关（`core/cli.py` JSON RPC、`.rev` 单文件防抖监听、复用 `update.sh --json` 安全更新护栏，并新增受 Token/Cookie 鉴权与 `allowedActions` 白名单保护的 `GET /api/plugins` 与 `POST /api/plugins/:id/action`）；前端拆为 11 份独立 CSS 与 17 份原生 ESM；
  - **4 语义槽位受控 SDUI（`render-plugin-slots.js`）**：支持 `topbar_badge`、`overview_card`（含 `cloud-sync` 一键同步卡）、`decision_meta_row`、`drawer_tab` 四个槽位与 6 种 v1 原语（`badge`/`stat_row`/`alert_list`/`key_value`/`markdown_card`/`link`），严禁第三方任意 JS/CSS 注入，外链仅放行 `http`/`https`，遇到未知未来 `kind` 自动安全降级展示纯文本；
  - **宽屏三栏联动 + 证据预览 + 一键「直接发」+ 5 秒真撤销**：超宽屏三栏（`≥ 1180px`）/ 中宽双栏 / 窄侧栏无缝切换；支持图片缩略图、HTTP `Range 206` 录屏倍速、Markdown 详报热刷新、`★` 推荐项一键发送与 5 秒零副作用撤回、`O` 键在途总览（含 Watchdog 5 态徽章与插件扩展卡）与深浅双主题。
- **防丢任务 Watchdog、零 Token 路由与总管模式（L1 → L2 → L3）**：
  - `core/watchdog.py` 统一驱动面板与 Hook 三方对账，标出 `active`、`ready_to_collect`、`stalled`、`blocked` 与 `next_ready`；
  - 新窗口发 `/dev-lead` 或 `/dev-lead <自然语言任务>` 零 Token 自动推荐对口大管家；多仓库协作可用 `/dev-lead --role meta director` 开总管，经 `core/cli.py dispatch` 原子派单。
- **安全快进更新、游标异步事件泵与自动会话名牌**：
  - `./update.sh` 共享四重安全护栏（受控主分支、干净工作区、`merge --ff-only`、插件漂移自愈），升级同步后自动幂等运行 `core/cli.py plugin sync`；
  - 事件泵经 `.pump.lock` 短命子进程按游标断点续传推送外部通知，发完即退、不驻留后台常驻进程；`PreTurn` 仅做纯 SQL 只读读取未过期插件告警并去重提醒。

## 快速安装

要求：`python3`（3.12+，仅用标准库含 `sqlite3`）、`node`（Node 20+；在 Antigravity Desktop 中自动复用宿主内置 Node，零 npm 依赖）。支持 macOS 与 Linux。

```bash
git clone https://github.com/rayyyduan/dev-lead.git
cd dev-lead
./install.sh
```

常用安装选项：
- `./install.sh --harness auto`（默认）：基于插件清单动态发现，始终安装 Antigravity + `~/.agents/skills/dev-lead`，并自动检测已存在的 `~/.claude`、`~/.cursor`、`~/.codex`（以及已装用户层自定义客户端插件）无损注册 Hook 与 Skill 软链
- `./install.sh --harness antigravity,claude,cursor,codex`（或 `--harness all`）：显式指定要安装的 Harness 列表
- `./install.sh --all-clients`：强制为全部受支持客户端（含 `~/.codebuddy` Skill 软链）创建配置，即使对应目录尚未存在
- `./install.sh --link-plugin`：以软链方式安装 Sidecar 插件，适合本地开发实时生效（默认复制安装，拉取代码后可用 `./update.sh --force-sync` 或重跑 `./install.sh` 同步）
- `./install.sh --native-hook`：本机有 Go 编译器时，自动编译并注册原生 Hook 二进制 `$DEV_LEAD_HOME/bin/dev-lead-hook`（配合常驻 `dev-lead-service` 实现 `PreToolUse` P95 ≤ 10ms 热路径，服务未启动时自动回退 Python）
- `./install.sh --no-mcp`：跳过向客户端配置文件写入 `"dev-lead"` 本地 MCP Server 条目

| 组件 | 安装位置 |
|---|---|
| 规范 Skill | `~/.agents/skills/dev-lead`（软链至仓库 `skills/dev-lead`，并按需软链至已选客户端） |
| Antigravity Hook & MCP | `~/.gemini/config/hooks.json`（仅 `"dev-lead"` 键）+ `~/.gemini/config/mcp_config.json`（无损仅管理 `mcpServers["dev-lead"]`） |
| Claude Code Hook、MCP & Agents | `~/.claude/settings.json` + `~/.claude.json`（无损仅管理 `mcpServers["dev-lead"]`）+ `~/.claude/agents/devlead_{scout,reviewer}.md` |
| Cursor Hook & MCP | `~/.cursor/hooks.json` + `~/.cursor/mcp.json`（无损仅管理 `mcpServers["dev-lead"]`） |
| Codex Hook | `~/.codex/hooks.json`（无损追加 `hooks` 数组；MCP 可按需 `codex mcp add dev-lead -- <repo>/scripts/dev-lead-mcp.sh`） |
| Antigravity Sidecar 插件 | `~/.gemini/config/plugins/dev-lead-panel/`（含 `agents/devlead_{scout,reviewer}.md`，选择 Antigravity 时安装） |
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

### 2. 内核 CLI、插件管理与独立面板

```bash
# 常驻 UDS 控制面与原生 Hook 热路径（可选，PreToolUse P95 <= 10ms，停服自动回退 Python）
./scripts/dev-lead-service.sh start                  # 后台启动本机 UDS 控制面（dev-lead.sock，0600）
./scripts/dev-lead-service.sh status                 # 查看运行态与实时 RPC 耗时
./scripts/dev-lead-service.sh stop                   # 优雅停服并清理 socket/pid
./scripts/dev-lead-service.sh install-launchd        # 生成 macOS LaunchAgent（Linux 用 install-systemd）
./scripts/build-native-hook.sh                       # 单独编译 Go 原生 Hook（或直接 ./install.sh --native-hook）

# 系统体检、硬预算上下文、结构化记忆、会话 PA 与本地 MCP
python3 core/cli.py doctor                           # 一键体检：四端能力台账、SQLite WAL、UDS 服务与插件健康
python3 core/cli.py context build --lead frontend --budget 2500
python3 core/cli.py session list                     # 全景会话分类（running/waiting_decision/stalled/archivable/orphan）
python3 core/cli.py session handoff --lead frontend --dry-run   # 预览 ≤2,500 Token 换班胶囊（去 --dry-run 真正建新窗并归档旧窗）
python3 core/cli.py session archive-done --idle-minutes 30      # 默认 dry-run 列出可归档旧会话（加 --apply 真正归档）
./scripts/dev-lead-mcp.sh                            # 启动零外依 stdio MCP Server（10 工具 + 2 资源）
python3 core/cli.py memory add --lead frontend --kind lesson --title "受保护设备铁律" --content "严禁触碰 local.md 受保护真机" --source-ref "doc:local-rules"
python3 core/cli.py memory search --lead frontend --query "受保护设备" --budget 500
python3 core/cli.py memory supersede --old-id <mem_id> --content "更新后的规则" --source-ref "adr:0007"
python3 core/cli.py memory list --lead frontend
python3 core/cli.py policy eval --action push --lead frontend --cwd /path/to/repo

# 独立浏览器启动决策工作台（适用于 Claude Code / Cursor / Codex / CLI）
./scripts/dev-lead-panel.sh --open                # 前台启动并自动打开浏览器
./scripts/dev-lead-panel.sh --background --open   # 后台守护启动并打开浏览器
./scripts/dev-lead-panel.sh --port 4310 --print-url

# 检查更新 / 安全快进更新并同步插件索引
./update.sh --check               # 只读检查远程新版本与本地插件漂移（可加 --json）
./update.sh                       # 仅在干净主分支执行 merge --ff-only 并同步插件与索引
./update.sh --force-sync          # 不拉取远程，直接重新同步本地插件副本

# 微内核插件管理与扩展命令（core/cli.py plugin / x）
python3 core/cli.py plugin sync                                      # 发现并同步内置/用户/工作区插件
python3 core/cli.py plugin list                                      # 列出所有插件状态、层级与兼容结果
python3 core/cli.py plugin doctor                                    # 全量插件体检与人话修复提示
python3 core/cli.py plugin enable builtin.git-safety-gate            # 启用插件（disable 停用）
python3 core/cli.py plugin trust <workspace-plugin-id>               # 信任工作区可执行插件并锁 SHA-256
python3 core/cli.py plugin install ./plugins/examples/local-daily-brief --approve-permissions
python3 core/cli.py plugin upgrade <id> <new-dir-or-zip>             # 带回滚与权限重签校验升级
python3 core/cli.py plugin uninstall <id> --purge-data               # 卸载并清空该插件 4 张隔离表与私有目录
python3 core/cli.py x daily-brief                                    # 调用已启用插件提供的扩展子命令

# 私有协调 Hub 与增量 Outbox 同步（core/cli.py hub & scripts/dev-lead-hub.sh）
./scripts/dev-lead-hub.sh start --port 8765          # 启动私有协调 Hub（自动生成 0600 Token）
./scripts/dev-lead-hub.sh status                     # 查看 Hub 健康状态与事件游标
./scripts/dev-lead-hub.sh install-systemd            # 生成 Linux systemd 用户服务
python3 core/cli.py hub domain-set --lead app --domain shared   # 设置隐私分域（local_only / metadata_only / shared）
python3 core/cli.py hub sync --hub-url http://127.0.0.1:8765 --token "$DEV_LEAD_HUB_TOKEN"
python3 core/cli.py hub lease-acquire --hub-url http://127.0.0.1:8765 --token "$DEV_LEAD_HUB_TOKEN" --resource-type task --resource-id t-1

# 离线快照备份与跨机迁移（core/cli.py sync）
python3 core/cli.py sync backends                                    # 查看可用同步后端与环境变量就绪度（零网络）
python3 core/cli.py sync configure --backend github --set repo=owner/dev-lead-state --set branch=main
python3 core/cli.py sync probe                                       # 探测连通性、鉴权与安全告警（如公开库提示）
python3 core/cli.py sync now                                         # 双向同步（拉取 -> 确定性合并 -> CAS 推送）
python3 core/cli.py sync status                                      # 本地纯只读查看当前同步后端与上次状态
python3 core/cli.py sync export --out ~/dev-lead-snapshot.json       # 导出 0600 便携快照（离线迁移/备份）
python3 core/cli.py sync import --in ~/dev-lead-snapshot.json --dry-run  # 预览离线合并差异（去 --dry-run 真正落盘）

# 核心任务、待拍板、实例专属规则、工单与总管派单 CLI
python3 core/cli.py instance list                                    # 查看全部实例与归属信息
python3 core/cli.py instance upsert --name reviewer --rules "专注安全审计，只报高危项"  # 或 --rules-file role.md
python3 core/cli.py decision create --lead frontend --title "是否升级依赖？" --opt "A*: 升级 | 已过单测" --opt "B: 暂缓"  # 省 --decision-id 自动分 P#
python3 core/cli.py intake --ext-ref "#1042" --title "修复登录 401" --cwd /path/to/repo
python3 core/cli.py handoff --ext-ref "#1042" --from frontend --to backend --note "后端鉴权问题"
python3 core/cli.py dispatch --from director --to auth-lead --title "修复 OAuth 回调超时" --task-id T12 --depends-on T11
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
| `O` | 切换「待拍板」/「在途总览」（配置云同步后含 `cloud-sync` 一键「立即同步」卡） |
| `Z` | 5 秒内撤销最近一次发送 |
| `Esc` | 依次关闭弹窗 → 关闭 Quick Look 预览 → 退出在途总览（输入框内优先退出焦态） |

## 状态目录与环境变量

所有持久状态与用户私有插件均保存在 `~/.local/share/dev-lead/`（核心数据与插件隔离表同库事务管理，敏感文件默认 `0600` 权限）：

```text
~/.local/share/dev-lead/
├── dev-lead.db                 # SQLite WAL Schema v5 数据库（核心表 + 硬内核 5 表 + memories/FTS5 + 4 插件表，0600）
├── dev-lead.sock               # 常驻 UDS 控制面套接字（0600，配合 Go 原生 Hook 消除热路径冷启动）
├── bin/dev-lead-hook           # Go 原生 Hook 二进制（通过 ./install.sh --native-hook 编译安装）
├── dev-lead.db.bak-pre-sync    # 每次云同步/离线导入落盘前自动滚动生成的热备（0600）
├── .rev                        # 单文件变更信号（内核写事务提交后原子递增，驱动面板 80ms 防抖推送 SSE）
├── .pump.lock                  # 异步事件泵非阻塞单工锁（0600）
├── preferences.md              # L1 全局长期偏好、回复风格与自动更新策略（纯 Markdown，可手改、可云同步）
├── local.md                    # L2 本机私有规则、受保护设备与本机覆写（纯 Markdown，可手改、永不云同步）
├── preferences.conflict-*.md   # 多机同步 preferences.md 双端分叉时的自动全文冲突备份（0600，按需生成）
├── .install-meta.json          # 安装来源仓库、Harness 与安装选项（0600）
├── .update-check.json          # 更新检查节流缓存（12 小时默认节流，0600）
├── .panel-url                  # 面板运行时自动写入的带 token 本机地址（0600）
├── plugins/                    # 用户级私有插件目录（与 ./update.sh 仓库更新完全隔离）
│   └── <plugin-id>/            # 含 dev-lead-plugin.json 与插件代码
└── <name>/
    ├── state.md                # 单向只读 Markdown 投影（含 readonly 标记，由 dev-lead.db 自动刷新）
    └── reports/
        ├── <id>.md             # 子代理完整调查/验证报告（纯 Markdown）
        └── <id>.summary.md     # ≤ 8 行简短结论（主对话只读此文件）
```

常用环境变量（均为可选覆写；云同步凭据严格禁止写入配置文件，统一走环境变量）：

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `DEV_LEAD_HOME` | `~/.local/share/dev-lead` | 自定义状态数据与用户插件根目录 |
| `DEV_LEAD_STYLE` | `local.md` → `preferences.md` | 覆写回复风格（`cat-latex` / `cat-plain` / `minimal`） |
| `DEV_LEAD_TOKEN_WARN` | `150000` | 上下文压缩提醒阈值（tokens） |
| `DEV_LEAD_STALL_MINUTES` | `25` | Watchdog 与 Hook 判定在途任务疑似停滞的分钟阈值 |
| `DEV_LEAD_AUTO_UPDATE` | `local.md` → `preferences.md`（默认 `notify`） | 自动更新策略（`notify` / `auto` / `off`） |
| `DEV_LEAD_MAX_LAYER_CHARS` | 4000 / 6000（按层） | 覆写单层规则注入的按行截断字符预算 |
| `DEV_LEAD_UPDATE_BRANCH` | `main` / `master` | 覆写允许自动快进更新的分支名 |
| `DEV_LEAD_HARNESS` | `auto` | `install.sh` 默认安装的 Harness 列表 |
| `DEV_LEAD_PANEL_PORT` | `0`（随机空闲端口） | `scripts/dev-lead-panel.sh` 监听的 `127.0.0.1` 端口 |
| `DEV_LEAD_DISABLE_ASYNC_PUMP` | `0` | 设为 `1` 可关闭 `append_event` 后的异步事件泵自动拉起 |
| `DEV_LEAD_WEBHOOK_URL` | 无 | `builtin.webhook-notifier` 目标飞书/Slack/通用 Webhook 地址 |
| `DEV_LEAD_SYNC_GITHUB_TOKEN` | 回退 `GITHUB_TOKEN` / `GH_TOKEN` / 本机 `gh` | `builtin.sync-github` 鉴权 Token |
| `DEV_LEAD_SYNC_S3_ACCESS_KEY_ID` / `DEV_LEAD_SYNC_S3_SECRET_ACCESS_KEY` | 回退 `AWS_*` | `builtin.sync-s3` 鉴权密钥（可选 `DEV_LEAD_SYNC_S3_SESSION_TOKEN`） |
| `DEV_LEAD_SYNC_WEBDAV_TOKEN` / `DEV_LEAD_SYNC_WEBDAV_PASSWORD` | 无 | `builtin.sync-webdav` Bearer Token 或 Basic 密码（用户名可用 `DEV_LEAD_SYNC_WEBDAV_USERNAME` 或配置 `username`） |
| `ANTIGRAVITY_CONFIG_DIR` | `~/.gemini/config` | 自定义 Antigravity 全局配置目录 |
| `DEV_LEAD_SKILL_DIR` | `~/.agents/skills/dev-lead` | 自定义主 Skill 软链目标路径 |

> GitHub / S3（R2/OSS/MinIO）/ WebDAV（坚果云/Nextcloud）复制即用配置示例与完整环境变量表见 [docs/manual/03-workflows.md](./docs/manual/03-workflows.md) 与 [docs/manual/05-ops-and-standards.md](./docs/manual/05-ops-and-standards.md)；面板高级选项与 HTTP API 详见 [plugins/dev-lead-panel/README.md](./plugins/dev-lead-panel/README.md)。

## 仓库目录结构

详细分层架构、插件隔离契约、云端同步协议与设计权衡见 [docs/architecture.md](./docs/architecture.md)。

```text
dev-lead/
├── install.sh                                  # 清单驱动一键幂等安装（--harness auto|... / --all-clients / --link-plugin）
├── update.sh                                   # 安全快进更新器（升级后自动幂等 core/cli.py plugin sync）
├── uninstall.sh                                # 清单驱动干净卸载全端 Hook/Skill/插件（完整保留状态数据）
├── CONTRIBUTING.md                             # 贡献指南、Conventional Commits、分支与发版规范
├── .dev-lead.md                                # 项目级协作红线与一键验证清单
├── core/                                       # Layer 1 SQLite WAL 微内核、云同步引擎与插件控制面（Python 3.12 标准库）
│   ├── schema.py                               # Schema v5（核心表 + 硬内核 5 表 + memories/FTS5 + 4 插件表）、升级热备与双向兼容检查
│   ├── memory.py                               # 结构化长期记忆、CJK/EN FTS5 切词检索（≤ 500 Token）、替代与任务沉淀
│   ├── service.py / context_builder.py / policy.py  # 本机常驻 UDS 控制面、硬预算上下文与结构化硬权限引擎
│   ├── hub.py / outbox_sync.py / notifications.py   # 私有协调 Hub、三级隐私分域同步与高信噪比合并通知
│   ├── layers.py                               # 四维规则分层加载、零子进程 git worktree 主仓回溯与按行安全截断
│   ├── store.py / store_decisions.py / store_comms.py  # 核心账本原子读写、90 天同步墓碑与异步泵触发
│   ├── projection.py                           # 单向只读 <name>/state.md 原子投影
│   ├── gate.py                                 # PreToolUse 内核 4 红线 + 内存预筛插件安全闸门链
│   ├── watchdog.py                             # 唯一的 5 态任务健康评估引擎
│   ├── router.py / directory.py                # 零 Token 路由、intake、handoff、总管 dispatch 与名录
│   ├── snapshots.py                            # 纯只读 /api/decisions 与 /api/overview 快照（含 harnesses + pluginSlots）
│   ├── sync.py / sync_envelope.py / sync_merge.py      # 便携快照信封 v1、确定性合并、0600 同步前热备与离线导入导出
│   ├── cli.py / cli_handlers.py / cli_plugin_handlers.py / cli_sync_handlers.py / utils.py  # 唯一写入口（含 plugin / sync / x）
│   └── plugins/                                # 微内核插件宿主（15 模块，全文件 ≤ 380 行）
│       ├── compat.py / manifest.py             # 4 轨版本解耦（含 sync.v1）、宽容解析、能力降级与 versions.json 回退
│       ├── store.py / store_state.py           # 4 插件表事务存储、64 KiB/4 MiB 配额与分级熔断器
│       ├── registry.py / staging.py / lifecycle.py / doctor.py  # 三层发现、信任墙、原子安装/升级回滚/卸载与体检
│       ├── runner.py / effects.py              # 快慢三态执行器、环境变量白名单清洗与单事务 effects 落盘
│       ├── sync_config.py / sync_runner.py     # 云同步后端发现、明文凭据拦截、CAS 冲突重试与 cloud-sync 总览卡
│       ├── pump.py                             # .pump.lock 单工游标异步事件泵、巡检与白名单动作 RPC（含 sync_now）
│       └── ui_slots.py                         # 纯只读 4 槽位 SDUI 装配与熔断提醒胶囊合成
├── hooks/                                      # Layer 2 极薄生命周期 Hook
│   ├── dev-lead-hook.py                        # Hook 主入口（Fail-Open + core/gate 拦截 + PreTurn 只读插件告警）
│   ├── layer_sync.py                           # 四维规则恢复去重与 4 键增量同步
│   └── messages.py                             # 恢复锚点、多端降级与提示文案拼装
├── plugins/
│   ├── builtin/                                # 12 个官方内置插件（每目录含 dev-lead-plugin.json）
│   │   ├── harness-antigravity/                # Antigravity 原生适配插件
│   │   ├── harness-claude/                     # Claude Code 适配插件
│   │   ├── harness-codex/                      # OpenAI Codex 适配插件
│   │   ├── harness-cursor/                     # Cursor 适配插件
│   │   ├── sync-github/                        # GitHub Contents API / gh CLI 云同步插件（SHA 冲突检测）
│   │   ├── sync-s3/                            # 纯标准库 AWS SigV4 对象存储同步插件（S3/R2/MinIO/OSS/COS/B2）
│   │   ├── sync-webdav/                        # RFC 4918 WebDAV 网盘同步插件（坚果云/Nextcloud/群晖）
│   │   ├── git-safety-gate/                    # 纯声明式 Git/敏感文件热路径安全闸门
│   │   ├── protected-device-guard/             # fail_closed 受保护真机/SSH 硬拦截插件
│   │   ├── github-intake/                      # 本机 gh Issue 拉取防撞单 + 滞留 PR 巡检 + x github-sync
│   │   ├── webhook-notifier/                   # 飞书/Slack/通用 Webhook 游标异步通知插件
│   │   └── repo-health-patrol/                 # 源码行数/AI 套话/孤儿分支巡检 + x health-patrol
│   ├── examples/
│   │   └── local-daily-brief/                  # 用户私有插件示范模板（subprocess_stdio + x daily-brief + 总览卡）
│   ├── harnesses/                              # 向后兼容门面 + 清单加载/安装器（base, registry, loader, spec_reader, hook_config, installer）
│   └── dev-lead-panel/                         # 决策工作台 Sidecar / 独立 Web UI 插件（零 npm 依赖）
│       ├── plugin.json
│       ├── README.md                           # 面板交互、4 槽位受控 SDUI、多端投递、API 与环境变量文档
│       ├── assets/logo.svg
│       └── sidecars/panel/
│           ├── sidecar.json                    # has_web_ui + SIDECAR_UI_ENTRYPOINT_AUX_PANE
│           ├── package.json
│           ├── server.mjs                      # 极薄组合根与托管更新调度器
│           ├── lib/
│           │   ├── http/                       # router, api-handlers, plugin-handlers, update-handlers, security, sse, preload
│           │   └── infra/                      # kernel-client, rev-watcher, transport, agentapi, updater-bridge, runtime-utils
│           ├── index.html                      # 宽屏三栏工作台 + 窄屏队列条 + 在途总览 + 4 槽位挂载点
│           ├── styles/                         # 11 份模块化深浅双主题 CSS（含 plugin-slots.css）
│           ├── app.js                          # 前端主控制器
│           └── client/                         # 17 份原生浏览器 ESM（含 render-plugin-slots.js）
├── docs/
│   ├── adr/                                    # 极简架构决策记录（ADR-0001..0007）
│   ├── architecture.md                         # 分层架构、微内核插件体系、云端同步、硬闸门与受控 SDUI 说明
│   └── manual/                                 # 完整产品需求与功能说明书（README.md + 01–06 章节，官网唯一源）
├── site/src/                                   # 双页静态官网源码（landing.{html,css,js} / docs.{html,css,js} / shared.css）
├── skills/dev-lead/SKILL.md                    # /dev-lead 大管家规范（含 Hook 恢复锚点 SSOT 与多端映射）
├── scripts/
│   ├── dev-lead-panel.sh                       # 独立浏览器决策面板启动器（无 Antigravity Desktop 依赖）
│   ├── build-site.py                           # 纯 Python 标准库双页官网编译器（输出 index.html + docs.html + .nojekyll）
│   └── check-standards.py                      # 零依赖规范校验器（+ standards_git / standards_repo / standards_plugins）
├── .githooks/                                  # 本地 Git Hooks（commit-msg / pre-commit / pre-push）
├── .github/
│   ├── pull_request_template.md                # PR 规范与验证级别自查模板
│   └── workflows/
│       ├── ci.yml                              # GitHub Actions 自动化验证（规范 + 语法 + 官网烟雾 + 全量测试）
│       └── pages.yml                           # GitHub Pages 自动编译并发布双页官网与说明书站
└── tests/
    ├── test_core_kernel.py                     # SQLite 内核、Schema v2 双向兼容、防撞单、硬闸门与快照单测
    ├── test_cloud_sync_kernel.py               # 云同步内核、信封 v1、墓碑、ext_ref 去重、三方偏好合并、CAS 重试与离线导入导出单测
    ├── test_cloud_sync_backends.py             # GitHub / S3(SigV4) / WebDAV 三后端协议、安全脱敏与双机 E2E 集成测试
    ├── test_plugin_base.py                     # 插件底座、4 轨兼容、信任墙、配额、熔断与生命周期单测
    ├── test_plugin_runner_and_gates.py         # 快慢三态 Runner、effects 单事务、热路径安全闸门与 x <cmd> 单测
    ├── test_plugin_integrations.py             # 游标异步泵、巡检、PreTurn 只读告警与 3 个内置业务插件集成测试
    ├── test_dev_lead_hook.py                   # Hook 恢复、SSOT、风格预设、对账提醒与自动名牌测试
    ├── test_harness_adapters.py                # 4 端内置插件化适配、动态注册表与第 5 客户端扩展测试
    ├── test_registry.py                        # 零 Token 路由、名录与总管派单 CLI 测试
    ├── test_sidecar_and_install.py             # Sidecar 兼容接口、安全加固与清单驱动多端安装/卸载测试
    ├── test_site_builder.py                    # 双页官网编译器（渲染/XSS/锚点/搜索索引/版本 SSOT/文案规则）单测
    ├── test_standards.py                       # 工程规范校验器单测（提交/分支/版本/SSOT/插件清单/500 行上限）
    ├── test_panel.mjs                          # 极薄 Node 网关、/api/plugins、动作白名单、.rev 监听与资源测试
    ├── test_harness_transport.mjs              # 声明式多端异步非阻塞投递与第 5 客户端自动接入测试
    ├── test_updater.mjs                        # updater-bridge 委托 update.sh 与独立模式禁自杀测试
    └── test_frontend.mjs                       # 前端纯模块与 4 槽位受控 SDUI（6 原语/未知 kind 降级/XSS 防护）单测
```

## 工程纪律与本地验证

本仓库采用零依赖、机器可执行的工程纪律（全仓源码单文件严格 ≤ 1000 行，零历史豁免，13 份插件清单全量机检）。参与开发或发版前请查阅 [CONTRIBUTING.md](./CONTRIBUTING.md) 与 [.dev-lead.md](./.dev-lead.md)，并启用仓库自带 Git Hooks：

```bash
# 1. 启用本地 Git Hooks（暂存卫生 + 提交格式 + 推送前分支/版本/SSOT/行数/清单校验 + 保护主干）
git config core.hooksPath .githooks

# 2. 运行仓库规范与一致性校验（分支名 + 四处版本 + SKILL/Hook SSOT + 行数上限 + 13 份插件清单）
python3 scripts/check-standards.py --all --tag v0.0.1

# 3. 检查 Shell 脚本语法与 3 份面板 JSON 清单
bash -n install.sh uninstall.sh update.sh scripts/dev-lead-panel.sh scripts/dev-lead-service.sh scripts/dev-lead-hub.sh scripts/build-native-hook.sh
python3 -m json.tool plugins/dev-lead-panel/plugin.json >/dev/null
python3 -m json.tool plugins/dev-lead-panel/sidecars/panel/sidecar.json >/dev/null
python3 -m json.tool plugins/dev-lead-panel/sidecars/panel/package.json >/dev/null

# 4. 官网双页构建烟雾检查
python3 scripts/build-site.py --out-dir site/dist

# 5. 运行全量测试（Python unittest + Node test + Go test）
python3 -m unittest discover -s tests -v
node --test tests/*.mjs
(cd native/dev-lead-hook && go test ./...)
```

## 卸载

```bash
./uninstall.sh
```

`uninstall.sh` 依据已发现的插件清单仅移除 `dev-lead` 的 Skill 软链、各端配置中的 `dev-lead` Hook 条目与 `dev-lead-panel` 插件，**完整保留** `~/.local/share/dev-lead/` 下的 `dev-lead.db`、私有插件目录 `plugins/`、偏好文件、简报与全部历史数据，以及用户原有的其他 Hook 和插件配置。

## License

[MIT](./LICENSE)
