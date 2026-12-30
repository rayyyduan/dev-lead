# Architecture & Design Rationale

`dev-lead`（`v0.0.1`）坚持 **零外部运行时依赖**（仅使用 Python 3.12 标准库含 `sqlite3` 与 FTS5、Node.js 20+ 内置模块、Go 标准库可选原生 Hook 与浏览器原生 ESM/CSS），采用 **四层清爽微内核架构（`core/` + `runtime/` + `plugins/` + `panel/`）**（Schema v8），配合 AST 依赖方向、核心业务词禁令与 **≤ 500 行单文件上限（配合只减不增棘轮）** 三道机器门禁，把领域账本、本地协议守护进程、可插拔扩展、面板前端与工程校验清晰隔离。

---

## 1. 四层清爽微内核与单向依赖

```mermaid
flowchart TB
    subgraph L1["Layer 1 - Pure Domain Microkernel (core/, 21 files, Schema v8)"]
        SKILL["skills/dev-lead/SKILL.md (SSOT Recovery Rules)"]
        DB["~/.local/share/dev-lead/dev-lead.db (Core + Hard Kernel + memories/FTS5 + mc_* + 4 Plugin Tables, 0600) + .rev"]
        PROJ["Readonly <name>/state.md + preferences.md + local.md + repo .dev-lead*.md + reports/*.md"]
        CORE["core/ (schema*, store*, verification, gate, layers, memory*, policy, context_builder, projection, task_titles, directory, extensions, utils)"]
    end

    subgraph L2["Layer 2 - Protocol, Daemon, MCP, Comm & Plugin Host (runtime/, 40 files)"]
        SVC["runtime/service.py (UDS dev-lead.sock) + hook_dispatch.py"]
        CLI["runtime/cli*.py + router.py + snapshots.py + watchdog.py + notifications.py"]
        MCP["runtime/mcp_server.py + mcp_tools.py + mcp_message_tools.py + mcp_recall_tools.py"]
        MC["runtime/message_center/ (center, dispatcher, routing, rpc, store, transports, http_bridge) + runtime/drivers/"]
        PHOST["runtime/plugins/ (manifest, store, store_state, registry, lifecycle, runner, effects, pump, doctor)"]
    end

    subgraph L3["Layer 3 - Plugins, Extensions & Thin Entrypoints (plugins/ + hooks/)"]
        BUILTIN["plugins/builtin/ (13 builtin plugins: 4 harnesses, 3 sync.v1, 2 gates, 4 integrations/notifiers)"]
        EXT["plugins/extensions/ (3 extension packs: harnesses, recall, sync)"]
        HARNESS["plugins/harnesses/ (installer, hook_config, mcp_config, runtime_drivers, antigravity_sessions)"]
        HOOK["hooks/ (dev-lead-hook.py, service_runner.py, mcp_runner.py, layer_sync.py, messages.py)"]
    end

    subgraph L4["Layer 4 - Thin Panel Gateway & Controlled SDUI Frontend (plugins/dev-lead-panel/)"]
        ROOT["sidecars/panel/server.mjs + lib/http/* + lib/infra/* + lib/host/*"]
        UI["app.js + client/*.js (Classic /app.bundle.js + /boot-guard.js + 4-Slot Controlled SDUI) + styles/*.css"]
    end

    subgraph GATES["Engineering Guardrails & Dual-Page Site (scripts/ + .githooks/ + CI)"]
        STD["scripts/check-standards.py (+ standards_git, standards_repo, standards_plugins, standards_architecture)"]
        SITE["scripts/build-site.py (docs/manual/ + site/src/ -> index.html + docs.html)"]
    end

    SKILL -. "Read SSOT anchor" .-> HOOK
    HOOK --> SVC
    HOOK --> EXT
    EXT --> CORE
    BUILTIN --> PHOST
    HARNESS --> HOOK
    SVC --> CORE
    CLI --> CORE
    MCP --> SVC
    MC --> CORE
    PHOST --> CORE
    CORE <--> DB
    CORE --> PROJ
    ROOT -- "UDS dev-lead.sock / runtime/cli.py" --> SVC
    ROOT -. "Watch .rev, preferences.md & local.md" .-> DB
    ROOT -- "Reverse register via dev-lead-runtime.sock" --> MC
    UI --> ROOT
    STD -. "Verify versions, SSOT, <=500 ratchet, AST layer-deps, core-terms, 14+3 manifests" .-> CORE
    STD -. "Verify 4-way version sync" .-> ROOT
```

### 各层职责与依赖边界

#### Layer 1 · 纯领域微内核与协议 SSOT（`core/` 21 文件 + `skills/dev-lead/SKILL.md`）

`core/` 只放零外依、零反向依赖、零业务/个人工具硬编码的领域内核（由 `--layer-deps` 与 `--core-terms` 零豁免机检守住）：

- **单一事务硬内核与 Schema v8 双向兼容（`core/schema.py`、`core/schema_extensions.py`）**：
  - 使用 Python 3.12 标准库 `sqlite3`（WAL 模式、`busy_timeout`、`0600` 权限）持久化核心 7 表、硬内核 5 表（`task_runs`/`evidences`/`leases`/`decision_deliveries`/`outbox_events`）、长期记忆与 FTS5（`memories`/`memories_fts`/`memory_tombstones`）、通信中心 8 张 `mc_*` 表、转录检索表、任务显式小标题 `short_title`（Schema v8）与 4 张插件隔离表；`state.md` 与 `.rev` 投影统一移至 `COMMIT` 之后执行。
  - Schema v1 → v8（`SCHEMA_VERSION = 8`、`MIN_READER_SCHEMA_VERSION = 1`）按顺序幂等迁移：升级前通过 SQLite `conn.backup()` 自动落盘 `0600` 热备 `dev-lead.db.bak-v<old>`；`open_db()` 校核 `meta_kv['min_reader_schema_version']`，兼容时允许旧内核安全读写核心表，不兼容时 Fail-Closed 抛出 `SchemaVersionError`。
- **账本、证据门禁与硬闸门（`core/store*.py`、`core/verification.py`、`core/gate.py`、`core/policy.py`、`core/projection.py`、`core/task_titles.py`）**：
  - 守住 10 态任务生命周期、活跃 `UNIQUE(ext_ref)` 防撞单、单调递增 `Lease(epoch)`、工作区指纹证据门禁（`code` 需 `TEST_VERIFIED`、`ui` 需 `RUNTIME_VERIFIED`）、双态拍板投递与 5 秒撤销窗；
  - `core/gate.py` 永远最先校验 `owner_mismatch`、`readonly_projection`、`cross_lead_boundary`、`ext_ref_collision` 四条内核硬红线，任何插件无权改判 `ALLOW`；
  - `core/policy.py` 纯粹按语义合并硬权限（允许取交集、禁止与人工确认取并集、限额取更严）并与 `leases` 联动，不含任何写死的个人工具词；
  - `core/extensions.py` 提供纯内存依赖倒置注册表，允许上层扩展注册 Hook 处理器、插件闸门、回合守卫、会话提供方、异步泵与通道入站目录，避免 `core/` 反向导入任何上层目录。
- **四维规则分层、硬预算上下文与长期记忆（`core/layers.py`、`core/context_builder.py`、`core/memory.py`、`core/memory_guard.py`）**：
  - 支持 L1 全局（`preferences.md`）→ L2 本机（`local.md`，永不云同步）→ L3 仓库（`.dev-lead.md` + `.dev-lead.local.md`，纯文件系统解析 `.git`/`commondir` 自动回溯主仓）→ L4 实例（`instances.rules_md`）；
  - `core/context_builder.py` 硬控恢复上下文 ≤ 2,500 Token，按需经 `core/memory.py`（中英文 CJK bigram FTS5）召回 ≤ 500 Token 记忆；`core/memory_guard.py` 负责墓碑防火墙、单条 240 Token 上限与敏感凭据拒录。
- **兼容 CLI 转发与压缩恢复规则 SSOT**：
  - `core/cli.py` 保留极薄兼容入口并转发至 `runtime/cli.py`；`skills/dev-lead/SKILL.md` 的标记区间与 `hooks/dev-lead-hook.py` 的 `FALLBACK_RECOVERY_RULES` 由 `scripts/check-standards.py --ssot` 强制一致。

#### Layer 2 · 协议、守护进程、MCP、通信中心与精简插件宿主（`runtime/` 40 文件）

`runtime/` 负责所有进程外协议、常驻服务、命令分发与插件调度，AST 门禁禁止其静态导入 `hooks/`、`plugins/builtin/`、`plugins/harnesses/`：

- **常驻 UDS 控制面与 Hook 注入（`runtime/service.py`、`runtime/hook_dispatch.py`）**：
  - 监听 `0600` 权限 `<home>/dev-lead.sock`，预热模块与 SQLite 连接池，配合可选 Go 原生 Hook（`native/dev-lead-hook/`）将 `PreToolUse` 压至 P95 ≤ 10 ms，服务未启动时自动回退 Python；
  - 由 `hooks/service_runner.py` 启动时注入完整 Hook 运行时与扩展包（`./scripts/dev-lead-service.sh` 与 `install.sh` 检测到旧 macOS `launchd` plist 仍指向 `core.service` 时会自动原地升级为 `hooks.service_runner`）。
- **本地 stdio MCP Server（`runtime/mcp_server.py`、`mcp_tools.py`、`mcp_message_tools.py`、`mcp_recall_tools.py`）**：
  - 纯标准库实现 JSON-RPC 2.0 over stdio（自适应 NDJSON 与 `Content-Length` 帧，协商 `2024-11-05` / `2025-03-26` / `2025-06-18`），优先复用 UDS `dev-lead-service`，停服无缝回退直连 `core/`；通过 `hooks/mcp_runner.py` 与 `scripts/dev-lead-mcp.sh` 启动。
- **CLI、只读快照、路由与 Watchdog（`runtime/cli*.py`、`runtime/snapshots.py`、`runtime/router.py`、`runtime/watchdog.py`、`runtime/notifications.py`）**：
  - 承载全部 CLI 子命令（`instance`、`task`、`decision`、`run`、`lease`、`memory`、`session`、`comm`、`plugin`、`sync`、`x`、`doctor` 等）、统一任务状态总览快照与 5 态诚实 Watchdog。
- **通信中心与平等驱动接口（`runtime/message_center/`、`runtime/drivers/`）**：
  - 在 `dev-lead-service` 内以独立 `asyncio` 线程托管 `dev-lead-runtime.sock` 与 `dev-lead-channel.sock`（双 `0600` + 同 UID 校验 + 1 MiB 帧上限），以及由插件清单 `httpBridge` 驱动的可选回环兼容 HTTP 桥接（`http_bridge.py`）；实现 M:N 通道路由、5 层 Echo Loop 防护、因果链预算、`claim_epoch` 乐观锁与平等四端 `RuntimeDriver` 注册表。
- **精简插件宿主（`runtime/plugins/`，9 核心模块）**：
  - 砍除 5 个过度包管理器模块（`compat.py`、`staging.py`、`sync_config.py`、`sync_runner.py`、`ui_slots.py`）后保留 `manifest.py`、`store.py`、`store_state.py`、`registry.py`、`lifecycle.py`、`runner.py`、`effects.py`、`pump.py`、`doctor.py`；
  - 继续守住三层发现（`plugins/builtin/` → `$DEV_LEAD_HOME/plugins/` → `<workspace>/.dev-lead/plugins/`）、工作区可执行插件 SHA-256 信任墙、`declarative`/`inproc_python`/`subprocess_stdio` 三态执行、环境变量白名单清洗、单事务声明式 `effects`、分级熔断（`fail_open` 3 次熔断，`fail_closed` 永不自动熔断放行）与 `.pump.lock` 短命异步事件泵。

#### Layer 3 · 内置插件、可插拔扩展包与薄入口（`plugins/` + `hooks/`）

- **13 个官方内置插件（`plugins/builtin/`）**：
  - **4 个客户端 Harness 插件**：`harness-antigravity`、`harness-claude`、`harness-codex`、`harness-cursor`；
  - **3 个云端状态同步插件（`sync.v1`）**：`sync-github`、`sync-s3`、`sync-webdav`；
  - **2 个安全闸门插件**：`git-safety-gate`（`declarative`）、`protected-device-guard`（`inproc_python` + `fail_closed`）；
  - **4 个业务集成与通知插件**：`github-intake`、`webhook-notifier`、`wecom-notifier`（v1.1.0，支持 `notifier.deliver` + `channel.v1` 群聊原群回复 + 清单声明 `httpBridge` 与 `inboundDir`）、`repo-health-patrol`。
- **3 个可插拔扩展包（`plugins/extensions/`，由 `dev-lead-extension.json` 声明）**：
  - `plugins/extensions/harnesses/`：注册四端 `RuntimeDriver`（`plugins/harnesses/runtime_drivers.py`）与 Antigravity 会话 PA（`plugins/harnesses/antigravity_sessions.py`）；
  - `plugins/extensions/recall/`：零模型跨会话转录检索（`transcript_search.py`）与纯内存回合预算守卫（`turn_guard.py`）；
  - `plugins/extensions/sync/`：便携快照信封 v1（`envelope.py`）、确定性合并（`merge.py`）与 CAS 同步引擎（`engine.py`）。
- **私有示范模板与薄入口**：
  - `plugins/examples/local-daily-brief/` 提供零外依私有插件示范；`plugins/harnesses/` 提供多端安装/卸载与 MCP 无损配置注册；
  - `hooks/` 包含 `dev-lead-hook.py`（生命周期 Hook）、`service_runner.py`（装配扩展包与 Hook 后拉起 `runtime/service.py`）、`mcp_runner.py`（装配扩展包后拉起 `runtime/mcp_server.py`）、`layer_sync.py` 与 `messages.py`。

#### Layer 4 · 极薄 Panel 网关与受控 SDUI 前端（`plugins/dev-lead-panel/`）

- **后端（`sidecars/panel/`）**：`server.mjs` + `lib/http/*` + `lib/infra/*` + `lib/host/*`（Antigravity 极薄反向注册 `HostDriver`，本地隔离 `ANTIGRAVITY_LS_ADDRESS` / `ANTIGRAVITY_CSRF_TOKEN` 零外传）；`kernel-client.mjs` 优先直连 UDS `dev-lead.sock`，停服回退 `runtime/cli.py`；`lib/http/client-bundle.mjs` 将原生 ESM 模块按 mtime 缓存打包为单一经典脚本 `/app.bundle.js`，避免 WebView `plugin://` 源拦截 ESM 导致白屏。
- **前端**：外置 `/boot-guard.js` 守卫 + `app.js` + `client/*.js` + `styles/*.css`（双主题高对比度 `--fg-body`），支持桌面三栏/中宽双栏/窄侧栏与 `< 720px` 手机 4 区极简决策台 PWA、统一任务状态清单、Quick Look 证据预览、5 秒撤回与 4 槽位受控 SDUI（6 种 v1 原语、禁止第三方任意 JS/CSS、未知 `kind` 纯文本降级）。

#### 工程门禁与双页官网编译器（`scripts/` + `.githooks/` + CI）

- **`scripts/check-standards.py`（配合 `standards_git.py`、`standards_repo.py`、`standards_plugins.py`、`standards_architecture.py`）**：
  - `--versions` / `--tag`：四处版本号同步（`core/utils.py`、`plugin.json`、`package.json`、`server.mjs`）及插件 `minKernelVersion`；
  - `--ssot`：`SKILL.md` 与 `hooks/dev-lead-hook.py` 恢复规则逐条同步；
  - `--file-size`：全仓源码默认 **≤ 500 行**，现存 29 个 507–936 行高内聚文件锁定在只减不增棘轮 `LEGACY_LINE_LIMITS`（涨 1 行即 FAIL）；
  - `--plugin-manifests`：校验全仓 14 份 `dev-lead-plugin.json` 与 3 份 `dev-lead-extension.json`；
  - `--layer-deps`（AST）：零豁免禁止 `core/` 导入 `plugins|hooks|runtime` 及 `runtime/` 静态导入 `hooks|plugins.builtin|plugins.harnesses`；
  - `--core-terms`：零豁免禁止 `core/` 出现 15 个业务/个人工具词。
- **`scripts/build-site.py`**：基于 `docs/manual/` 与 `site/src/` 零依赖编译双页静态官网（`index.html`、`docs.html`、`.nojekyll`）。

---

## 2. 核心时序：拍板投递、SQLite 事务提交与 `.rev` 实时同步

```mermaid
sequenceDiagram
    participant U as User (Panel UI)
    participant GW as Thin Node Gateway (api-handlers + transport)
    participant RT as Runtime UDS / CLI (runtime/service.py & cli.py)
    participant DB as dev-lead.db (SQLite WAL v8) & .rev
    participant PUMP as Async Event Pump (runtime/plugins/pump.py)
    participant HK as Hook (hooks/dev-lead-hook.py)
    participant A as Dev Lead Agent

    U->>U: 点击「直接发」或发送决定 (5s 撤销窗, 150ms 切下一条)
    U->>GW: POST /api/decide (Token 校验 + requestId 幂等)
    GW->>RT: UDS/CLI decision-submit (记 decision_deliveries / pending_ack / inbox / events)
    RT->>DB: core/store_decisions 单事务落盘 -> COMMIT 后投影只读 state.md 与 .rev
    RT-)PUMP: 事务外 Fail-Open 触发短命 pump-events (.pump.lock 防重入)
    PUMP->>PUMP: 按 plugin_cursors 推给已启用 notifier (webhook / wecom)
    GW-->>U: 200 OK + SSE state_changed
    Note over HK,DB: 目标大管家下轮触发 Hook
    HK->>DB: core.drain_inbox() 原子排空 + 只读查未过期 plugin_ui_state 告警
    HK-->>A: 注入 "[dev-lead 面板待执行拍板]" 与去重插件提醒
    A->>RT: runtime/cli.py decision resolve (执行决定并结单)
    RT->>DB: 事务更新 decisions + 刷新只读 state.md + 推进 .rev
    DB-->>GW: rev-watcher 80ms 防抖推送 SSE state_changed
    U->>GW: GET /api/decisions -> decisions-snapshot (含 harnesses + pluginSlots)
    GW-->>U: 返回最新队列与受控插件槽位 (pending_ack 自动清零)
```

---

## 3. 核心数据流：闸门执行链、云端状态同步与受控 SDUI 槽位

```mermaid
flowchart LR
    subgraph GATE["PreToolUse Gate Chain (core/gate.py + runtime/plugins/runner.py)"]
        TI["NormalizedEvent (tool_name, tool_input)"] --> CORE4["Kernel 4 Hard Rules (Always First, Unbypassable)"]
        CORE4 -- "ALLOW" --> FILTER["In-Memory pre_tool_filter (0 importlib on miss)"]
        FILTER -- "Hit" --> PG["Plugin Gates (declarative <2ms / inproc_python)"]
        PG -- "fail_closed error" --> DENY["DENY + plugin disable escape hint"]
        PG -- "fail_open 3 errors" --> TRIP["Circuit Breaker (10m..60m) + Topbar Pill"]
    end

    subgraph SYNC["Cloud State Sync (plugins/extensions/sync/* + sync.v1 plugins)"]
        SCLI["CLI sync now / plugin action sync_now"] --> SRUN["sync/engine.py (CAS retry <= 3)"]
        SRUN -- "sync.probe/fetch/put" --> SPLUG["sync-github / sync-s3 / sync-webdav (4 MiB cap, HTTPS)"]
        SPLUG -- "Envelope v1 (SHA-256)" --> SMERGE["sync/merge.py (Tombstones + ext_ref dedup + 3-way pref)"]
        SMERGE --> SBAK["conn.backup() 0600 -> Single BEGIN IMMEDIATE TX"]
    end

    subgraph EFFECTS["Async Plugin Effects & Hook Patrol Alerts"]
        RUN["subprocess_stdio Plugins (github-intake / repo-health-patrol / local-daily-brief)"] --> EFF["Single-TX effects (intake / kvPut / uiSlots / cursors)"]
        EFF --> UITBL["plugin_ui_state + manifest allowedActions"]
        UITBL --> HOOKA["hooks/dev-lead-hook.py PreTurn Alert Read"]
    end
```

---

## 4. 关键架构取舍说明

| 议题 | 设计选择 | 理由 |
|---|---|---|
| **四层物理拆分 + 依赖倒置** | `core/`（纯领域）← `runtime/`（协议/守护进程/宿主）← `plugins/` + `hooks/`（可插拔能力与入口）← `panel/`（Web UI），由 `core/extensions.py` 解耦注册 | 避免 `core/` 退化为万能杂物间，AST 与业务词机检让分层约束长期可执行。 |
| **主动做减法砍除闲置模块** | 删除零调用的 `core/hub*.py`、`core/outbox_sync.py`、`core/library.py`、`core/read_state.py` 与插件宿主 5 个重型包管理模块 | 减少维护负担与认知噪音，多机状态同步继续由精简的 `plugins/extensions/sync/` + `sync.v1` 插件承担。 |
| **单一精简插件宿主（`runtime/plugins/`）** | 插件控制面统一放在 `runtime/plugins/`，Node 面板仅透传 JSON 与受控槽位 | 避免跨语言双宿主状态漂移，所有权限检查、配额与熔断在单一宿主执行。 |
| **Schema v8 隔离演进与双向兼容** | 升级前 `conn.backup()` 生成 `0600` 热备；`min_reader_schema_version = 1` | 升级不破坏旧数据，兼容时旧内核可安全读写核心表，卸载 `--purge-data` 零残留且永不动核心账本。 |
| **常驻 UDS + Go 原生 Hook + plist 自愈** | `hooks.service_runner` 托管 `dev-lead.sock` 预热连接池，Go 二进制直连压缩热路径至 P95 ≤ 10 ms；`install.sh` 与 `dev-lead-service.sh` 自动将旧 `core.service` plist 原地升级 | 消除高频 `PreToolUse` 冷启动，同时保证老用户升级后常驻服务零故障平滑切换。 |
| **四维规则正交分层** | `preferences.md` / `local.md` / `.dev-lead*.md`（worktree 零子进程继承主仓） / `instances.rules_md` | 隔离本机私有设备与共享规则，普通轮次按 4 个指纹键增量同步，无变更零注入。 |
| **热路径零开销与分级熔断** | 内核 4 红线永远先判；`pre_tool_filter` 内存预筛；`fail_open` 3 次熔断、`fail_closed` 永不自动熔断放行 | 普通命令零插件加载开销，高敏安全闸门遇异常宁拦勿放，并给出清晰逃生命令。 |
| **≤ 500 行红线 + 只减不增棘轮** | 新文件与其余文件严格 ≤ 500 行，现存 29 个 507–936 行高内聚文件按精确行数锁入 `LEGACY_LINE_LIMITS` 棘轮，涨 1 行即 FAIL | 锁死文件膨胀，同时避免为了凑行数机械拆碎高内聚模块。 |
