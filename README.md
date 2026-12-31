# dev-lead

Multi-harness Dev Lead workflow (Antigravity, Claude Code, Codex, Cursor, and custom harness plugins) backed by a zero-dependency Python SQLite WAL microkernel, three-layer plugin architecture, multi-machine cloud state sync (`sync.v1`: GitHub / S3 / WebDAV + offline export/import), `PreToolUse` runtime hard gates, anti-loss Watchdog, and ultra-thin Controlled SDUI Decision Workbench panel.

研发大管家（`v0.0.1`）：让你同时管多个并行任务时，主对话专注需求对齐、拍板、轻量速查直办与说人话汇报，高噪音排查、耗时构建测试与正式写码外包给子代理隔离执行。底层采用 **四层清爽微内核架构（`core/` + `runtime/` + `plugins/` + `panel/`）**（SQLite WAL Schema v8）：纯领域 `core/` 守住 10 态任务、证据验收门禁、单调 `Lease(epoch)`、四维规则分层与结构化 FTS5 长期记忆（单次召回硬控 ≤ 500 Token）；`runtime/` 承载常驻 UDS 服务（配合 Go 原生 Hook 消除冷启动）、本地 stdio MCP Server、通信中心与精简插件宿主；`plugins/` 容纳 13 个内置插件与 3 个扩展包（四端驱动与会话 PA、跨会话召回与回合守卫、多机 `sync.v1` 同步）；`panel/` 提供桌面三栏与手机 4 区受控 SDUI 决策工作台。

> **在线官网（GitHub Pages）**：[https://rayyyduan.github.io/dev-lead/](https://rayyyduan.github.io/dev-lead/) · **完整产品需求与功能说明书**：[docs/manual/README.md](./docs/manual/README.md) · **本地构建预览**：`python3 scripts/build-site.py --out-dir site/dist`（零外部依赖生成 `index.html` 官网首页 + `docs.html` 6 章说明书阅读器）

## 核心能力全景

- **原生客户端扩展全景打通（本地零外依 MCP Server + 专职 Subagents + 会话 PA）**：
  - **本地 stdio MCP Server（`runtime/mcp_server.py` + `scripts/dev-lead-mcp.sh`）**：纯 Python 标准库实现 JSON-RPC 2.0 over stdio（同时兼容 NDJSON 与 `Content-Length` 帧，支持 `2024-11-05` / `2025-03-26` / `2025-06-18` 协议协商），优先复用常驻 UDS `dev-lead-service`，停服无缝直连 `core/`；暴露强 Schema 核心工具（任务、拍板、存证、记忆、会话、通信中心与跨会话召回）与 **2 个原生资源**（`devlead://overview`、`devlead://lead/{lead}/context`）；
  - **统一会话全景 PA（`plugins/harnesses/antigravity_sessions.py` + `runtime/cli.py session`）**：直连 Antigravity `ConversationService` 与 SQLite `session_bindings` 交叉对齐，按 `running`/`waiting_decision`/`stalled`/`archivable`/`orphan` 5 类归档，支持 ≤2,500 Token 交接胶囊一键 `handoff` 与默认 `dry_run=true` 的 `archive-done`；无 `ANTIGRAVITY_LS_ADDRESS` 时自动降级纯 SQLite 视图并标注 `hostApiAvailable: false`；
  - **3 个开箱即用原生专职 Subagents**：`plugins/dev-lead-panel/agents/devlead_scout.md`（只读检索与根因排查）、`devlead_worker.md`（写码重构实现，固化 `WHERE`/`DON'T` 与改动审查三问）与 `devlead_reviewer.md`（独立清白视角代码审查，内置实证 Blocker 铁律、`APPROVE_WITH_NITS` 与 1–2 轮收敛封顶），Antigravity 与 Claude Code（软链至 `~/.claude/agents/`）双端生效。
  - **超薄 `SKILL.md` + 按需 `references/` 卡片与 `doctor` 启动 Context Bill**：常驻主技能压薄至 ~1.9K tokens（较原先省 ~79%），低频细则按阶段拆入 `skills/dev-lead/references/{setup-guide,worker-rules,review-and-routing,advanced-ops}.md`（按需加载、不计入启动常驻账单），`core/cli.py doctor` 新增 `contextBill` 启动 Token 账单体检。
- **结构化长期记忆与中英文 FTS5 检索（`core/memory.py` + `core/memory_guard.py`）**：
  - 维护 `memories` 表、`memories_fts` 虚拟表与 `memory_tombstones` 遗忘墓碑防火墙，强制每条记忆携带非空 `source_ref` 溯源，限制单条 ≤ 240 Token 并拦截敏感凭据入库，支持 `global`/`project`/`lead` 作用域、有效期过滤与单事务 `supersede_memory` 新旧替代；
  - 通过 `search_tokens` 列实现英文标识符拆分 + 中文 CJK bigram 切词与单字回退，配合 BM25 排序与 **≤ 500 Token** 硬预算控制，接入 `context.build` 按需召回与 `runtime/cli.py memory add|search|supersede|list|distill|forget|audit`；10 万任务与 5 万记忆压测 P95 均低于 100 ms。
- **四维规则分层与实例专属角色（零子进程 worktree 感知）**：
  - **L1 全局（`preferences.md`）→ L2 本机（`local.md`）→ L3 仓库（`.dev-lead.md` + `.dev-lead.local.md`）→ L4 实例（`instances.rules_md`）**：按生效范围与同步边界清晰拆分，后层覆盖前层并按行安全截断；`local.md` 与 `.dev-lead.local.md` 永不云同步，`.dev-lead.local.md` 同时受 `.gitignore` 与暂存门禁保护；
  - **git worktree 自动继承 + 4 键增量同步**：纯文件系统解析 `.git` 与 `commondir`，在子 worktree 自动继承主仓 `.dev-lead.local.md`（并支持子 worktree 局部覆写）；Hook 恢复锚点对 `state.md` 里的 `## 专属角色与规则` 自动去重，普通轮次改哪一层只推哪一层，无变化零注入；
  - **统一覆写与真机护栏**：回复风格与自动更新策略均遵循 `ENV > local.md > preferences.md`；`protected-device-guard` 优先读取 `local.md` 并叠加 `preferences.md`；单实例角色规则通过 `runtime/cli.py instance upsert --rules / --rules-file` 管理并随 `sync.v1` 双向兼容同步。
- **通信中心（Message Center）、平等四端驱动与跨会话召回（Schema v6–v8）**：
  - **3-Socket 隔离与平等四端 `RuntimeDriver`**：`dev-lead-service` 除热路径 `dev-lead.sock` 外，以独立 `asyncio` 线程托管 `dev-lead-runtime.sock` 与 `dev-lead-channel.sock`（双 `0600` + 同 UID 校验），统一调度 Antigravity（反向注册 `HostDriver`）、Claude Code、Codex、Cursor 四端驱动及 `channel.v1` 双向企微（群聊原群回复、单聊兼容）；
  - **零模型跨会话召回与纯内存回合守卫（`plugins/extensions/recall/`）**：`PreTurn` 以 ≤15 ms 时间预算增量同步转录并预检召回历史线索；`PreToolUse` 以 <0.1 ms 纯内存计数提醒主对话及时外包重活（默认 `soft` 模式，可设 `DEV_LEAD_TURN_GUARD=hard`）。
- **手机端 4 区极简决策台 PWA（桌面三栏保持完整兼容）**：
  - 视口 `< 720px` 或访问 `/?view=mobile` 自动进入手机 4 区极简首页（桌面与手机可一键互切，手机端不放聊天写码框），聚焦「待我决定（≥44px 触控选项、推荐项提示、服务端 5 秒撤回与弱网同 `requestId` 幂等重试）」「出现异常」「待我验收（证据级别徽章 + 详报预览）」「折叠全部任务」，支持安装为主屏 PWA（`/manifest.webmanifest`）。
- **多机云端状态同步与离线迁移（`plugins/extensions/sync/` + `sync.v1` 插件，默认纯本地零网络）**：
  - **内核独占写权 + 便携快照信封 v1**：未配置云同步时零网络请求；导出携带 `preferences`、`instances`（含 `rules_md`，兼容旧版快照不误擦本机规则）、`tasks`、`decisions`、`inbox` 与 90 天墓碑，彻底剥离 `local.md` / `.dev-lead.local.md`、本机路径（`workspace`/`owner_cwd`/绝对 `summary_path`）、会话归属（`owner_*`/`session_bindings`/`monitors_json`）、`agent_id`/`pending_ack` 与插件运行态；信封自带 `contentSha256` 校验与 `minReaderEnvelopeVersion` Fail-Closed 前向安全守卫；
  - **无损确定性合并 + 防复活 + CAS 并发重试**：删除操作同事务写 90 天墓碑防多机复活；并发新增相同 `ext_ref` 活跃任务自动按规则去重并记录冲突，避免触发 `UNIQUE(ext_ref)` 报错；`preferences.md` 三方比对分叉时保留较新版并将被覆盖全文备份为 `preferences.conflict-<ts>.md`；写库前自动经 `conn.backup()` 生成 `0600` 热备 `dev-lead.db.bak-pre-sync`；推送遇版本冲突自动 `fetch → 合并 → 重试 put`（最多 3 次）；
  - **内置 3 个零依赖云同步后端 + 凭据绝不落盘**：自带 **GitHub**（Contents API Token 或本机 `gh` CLI 自动回退，公开库显式警告）、**S3 兼容存储**（纯标准库 AWS SigV4，兼容 AWS S3 / Cloudflare R2 / MinIO / 阿里云 OSS / 腾讯云 COS / Backblaze B2）、**WebDAV**（兼容坚果云 / Nextcloud / 群晖，支持 Bearer / Basic 与自动 `MKCOL` 建目录）；`sync configure` 硬拦截敏感键拒写明文配置、默认强制 HTTPS、报错自动 `[已脱敏]`；支持 `sync export/import` 离线迁移与面板在途总览 `cloud-sync` 卡片一键「**立即同步**」。
- **微内核插件架构（新增功能 = 新增插件）**：
  - **Schema v8 隔离演进与双向兼容**：在 `dev-lead.db` 维护核心 7 表、硬内核 5 表（`task_runs`/`evidences`/`leases`/`decision_deliveries`/`outbox_events`）、记忆表与 FTS5 索引（`memories`/`memories_fts`/`memory_tombstones`）、通信中心 8 张 `mc_*` 表、任务显式小标题 `short_title` 以及 4 张插件隔离表（`plugins`/`plugin_kv`/`plugin_ui_state`/`plugin_cursors`）；旧库升级前经 `conn.backup()` 自动生成 `0600` 热备 `dev-lead.db.bak-v<old>`，`MIN_READER_SCHEMA_VERSION = 1` 允许兼容旧内核安全读写核心表，卸载 `--purge-data` 零残留且永不动核心账本；
  - **三层发现与安全隔离**：按 `plugins/builtin/` → `$DEV_LEAD_HOME/plugins/` → `<workspace>/.dev-lead/plugins/` 发现，保护 `builtin.*` 禁外部覆写；工作区可执行插件默认 `untrusted`，须执行 `plugin trust` 锁 SHA-256 指纹且改动即失效；支持 `declarative`（< 2ms）、`inproc_python`（只读门面零裸连接）、`subprocess_stdio`（敏感环境变量剥离 + 1 MiB / `sync.v1` 4 MiB 输出上限）三态执行与单事务声明式 `effects` 原子落盘；
  - **内置 13 个插件开箱即用 + 私有插件示范模板**：4 个客户端 Harness 插件（`harness-antigravity` / `harness-claude` / `harness-codex` / `harness-cursor`，清零 6 处客户端硬编码）+ 3 个云端同步插件（`sync-github` / `sync-s3` / `sync-webdav`）+ `git-safety-gate`（拦截 `git push --force/-f`、`git reset --hard` 与写 `.env`）+ `protected-device-guard`（`fail_closed` 真机操作硬拦截）+ `github-intake`（经 `gh` 拉取 Issue 防撞单入库与滞留 PR 巡检）+ `webhook-notifier`（游标异步推飞书/Slack/通用 Webhook）+ `wecom-notifier`（`channel.v1` 双向企微与异步通知）+ `repo-health-patrol`（大文件/套话/孤儿分支巡检），另附 `plugins/examples/local-daily-brief/` 私有开发模板。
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
  - `runtime/watchdog.py` 统一驱动面板与 Hook 三方对账，标出 `active`、`ready_to_collect`、`stalled`、`blocked` 与 `next_ready`；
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

### 对话式零废话初始化（推荐）

装完 `./install.sh` 后，打开你的 AI 客户端直接发一句 `/dev-lead`（或把本仓库路径丢给 Agent 说「帮我初始化 dev-lead」）：
- Agent 会自动按需读取 `skills/dev-lead/references/setup-guide.md`，静默探测当前 Git 仓库、分支、已装四端客户端与 `doctor` 运行态（本机能查出的绝不反问）；
- 输出 **1 屏带推荐默认值的确认单**（首实例名、回复风格、常驻 UDS / 原生 Hook、决策面板入口），回复 `OK` 一键落盘即可开工。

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
| Claude Code Hook、MCP & Agents | `~/.claude/settings.json` + `~/.claude.json`（无损仅管理 `mcpServers["dev-lead"]`）+ `~/.claude/agents/devlead_{scout,worker,reviewer}.md` |
| Cursor Hook & MCP | `~/.cursor/hooks.json` + `~/.cursor/mcp.json`（无损仅管理 `mcpServers["dev-lead"]`） |
| Codex Hook | `~/.codex/hooks.json`（无损追加 `hooks` 数组；MCP 可按需 `codex mcp add dev-lead -- <repo>/scripts/dev-lead-mcp.sh`） |
| Antigravity Sidecar 插件 | `~/.gemini/config/plugins/dev-lead-panel/`（含 `agents/devlead_{scout,worker,reviewer}.md`，选择 Antigravity 时安装） |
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
python3 core/cli.py doctor                           # 一键体检：四端能力台账、SQLite WAL、UDS 服务、启动 Context Bill 与插件健康
python3 core/cli.py context build --lead frontend --budget 2500
python3 core/cli.py session list                     # 全景会话分类（running/waiting_decision/stalled/archivable/orphan）
python3 core/cli.py session handoff --lead frontend --dry-run   # 预览 ≤2,500 Token 换班胶囊（去 --dry-run 真正建新窗并归档旧窗）
python3 core/cli.py session archive-done --idle-minutes 30      # 默认 dry-run 列出可归档旧会话（加 --apply 真正归档）
./scripts/dev-lead-mcp.sh                            # 启动零外依 stdio MCP Server（17 工具 + 2 资源）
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
python3 core/cli.py plugin uninstall <id> --purge-data               # 卸载并清空该插件 4 张隔离表与私有目录
python3 core/cli.py x daily-brief                                    # 调用已启用插件提供的扩展子命令

# 多机云端状态同步与离线迁移（runtime/cli.py sync）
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
| `O` | 切换「待拍板」/「在途总览」 |
| `Z` | 5 秒内撤销最近一次发送 |
| `Esc` | 依次关闭弹窗 → 关闭 Quick Look 预览 → 退出在途总览（输入框内优先退出焦态） |

## 状态目录与环境变量

所有持久状态与用户私有插件均保存在 `~/.local/share/dev-lead/`（核心数据与插件隔离表同库事务管理，敏感文件默认 `0600` 权限）：

```text
~/.local/share/dev-lead/
├── dev-lead.db                 # SQLite WAL Schema v8 数据库（核心表 + 硬内核 + memories/FTS5 + mc_* + 4 插件表，0600）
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
├── install.sh                                  # 清单驱动一键幂等安装（含 Sidecar 热重载与旧 macOS launchd plist 自愈）
├── update.sh                                   # 安全快进更新器（升级后自动同步插件与 SQLite 插件索引）
├── uninstall.sh                                # 清单驱动干净卸载全端 Hook/Skill/插件（完整保留状态数据）
├── CONTRIBUTING.md                             # 贡献指南、Conventional Commits、分支与发版规范
├── .dev-lead.md                                # 项目级协作红线与一键验证清单
├── core/                                       # Layer 1 纯领域微内核（21 文件，零反向依赖、零业务词硬编码）
│   ├── schema.py / schema_extensions.py        # Schema v8 建表、幂等迁移、升级热备与双向兼容校验
│   ├── store.py / store_decisions.py / store_comms.py / store_runs.py  # 账本、租约、投递与 90 天墓碑原子读写
│   ├── verification.py / gate.py / policy.py   # 工作区指纹证据门禁、PreToolUse 4 红线与结构化硬权限合并
│   ├── layers.py / context_builder.py / memory.py / memory_guard.py    # 四维规则分层、硬预算上下文与 FTS5 记忆守卫
│   ├── projection.py / task_titles.py / directory.py / extensions.py / errors.py / utils.py / cli.py
├── runtime/                                    # Layer 2 协议、守护进程、MCP、通信中心与精简插件宿主（40 文件）
│   ├── service.py / hook_dispatch.py           # 常驻 UDS 控制面（dev-lead.sock）与 Hook 依赖倒置注册
│   ├── mcp_server.py / mcp_tools.py / mcp_message_tools.py / mcp_recall_tools.py  # 零外依 stdio MCP Server
│   ├── cli.py / cli_*_handlers.py / router.py / snapshots.py / watchdog.py / notifications.py
│   ├── message_center/                         # 通信中心（3-Socket 隔离、M:N 路由、防环、可选回环 HTTP 桥接）
│   ├── drivers/                                # 平等四端 RuntimeDriver 抽象基类与注册表
│   └── plugins/                                # 精简插件宿主（9 模块：manifest, store*, registry, lifecycle, runner, effects, pump, doctor）
├── hooks/                                      # Layer 3 薄入口与生命周期 Hook
│   ├── dev-lead-hook.py / layer_sync.py / messages.py  # 生命周期 Hook（Fail-Open + core/gate 硬拦截 + 恢复锚点）
│   ├── service_runner.py                       # 装配扩展包与 Hook 后启动 runtime/service.py（launchd/systemd 入口）
│   └── mcp_runner.py                           # 装配扩展包后启动 runtime/mcp_server.py
├── plugins/                                    # Layer 3 内置插件、扩展包与面板（Layer 4）
│   ├── builtin/                                # 13 个官方内置插件（4 Harness + 3 sync.v1 + 2 安全闸门 + 4 集成/通知）
│   ├── extensions/                             # 3 个可插拔扩展包（harnesses / recall / sync）
│   ├── harnesses/                              # 客户端安装/卸载、MCP 无损配置、四端驱动与 Antigravity 会话 PA
│   ├── examples/local-daily-brief/             # 用户私有插件示范模板
│   └── dev-lead-panel/                         # Layer 4 决策工作台 Sidecar / 独立 Web UI + 手机 4 区 PWA
├── docs/                                       # 极简 ADR（ADR-0001..0010）、分层架构与 6 章产品说明书
├── site/src/                                   # 双页静态官网源码
├── skills/dev-lead/SKILL.md                    # /dev-lead 大管家规范与 Hook 恢复锚点 SSOT
├── scripts/                                    # dev-lead-service.sh / dev-lead-mcp.sh / dev-lead-panel.sh / check-standards.py / build-site.py
├── .githooks/                                  # 本地 Git Hooks（commit-msg / pre-commit / pre-push）
└── tests/                                      # Python unittest + Node test 自动化测试套件
```

## 工程纪律与本地验证

本仓库采用零依赖、机器可执行的工程纪律（单文件硬上限 ≤ 500 行配合现存高内聚文件只减不增棘轮，零豁免 AST 依赖方向与核心业务词禁令，14 份插件清单 + 3 份扩展清单全量机检）。参与开发或发版前请查阅 [CONTRIBUTING.md](./CONTRIBUTING.md) 与 [.dev-lead.md](./.dev-lead.md)，并启用仓库自带 Git Hooks：

```bash
# 1. 启用本地 Git Hooks（暂存卫生 + 提交格式 + 推送前全量门禁 + 保护主干）
git config core.hooksPath .githooks

# 2. 运行仓库规范与一致性校验（8 项门禁：分支/版本/Tag/SSOT/500 行棘轮/清单/AST 依赖/核心业务词）
python3 scripts/check-standards.py --all --tag v0.0.1

# 3. 检查 Shell 脚本与 Git Hooks 语法，以及 3 份面板 JSON 清单
bash -n install.sh uninstall.sh update.sh scripts/dev-lead-panel.sh scripts/dev-lead-service.sh scripts/dev-lead-mcp.sh .githooks/commit-msg .githooks/pre-commit .githooks/pre-push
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
