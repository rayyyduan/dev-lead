# Architecture & Design Rationale

`dev-lead`（`v0.5.0`）坚持 **零外部运行时依赖**（仅使用 Python 3.12 标准库含 `sqlite3`、Node.js 20+ 内置模块与浏览器原生 ESM/CSS），通过清晰的分层架构把「SQLite WAL 领域内核、多端插件化 Hook、极薄 Node HTTP/SSE 网关、模块化面板前端、仓库工程门禁」彻底解耦，全仓 69 份源码文件全部控制在 **≤ 500 行**（零历史豁免）。

---

## 1. 总体分层架构与单向依赖

```mermaid
flowchart TB
    subgraph L1["Layer 1 - SQLite WAL Kernel & Protocol SSOT (core/ + skills/)"]
        SKILL["skills/dev-lead/SKILL.md (SSOT Recovery Rules)"]
        DB["~/.local/share/dev-lead/dev-lead.db (SQLite WAL 0600) + .rev"]
        PROJ["Readonly <name>/state.md + preferences.md + reports/*.md"]
        CORE["core/ (schema, store, projection, migration, gate, watchdog, router, snapshots, cli.py)"]
    end

    subgraph L2["Layer 2 - Pluggable Harness Layer & Thin Hook (plugins/harnesses/ + hooks/)"]
        HARNESS["plugins/harnesses/ (base, registry, antigravity, claude, codex, cursor)"]
        HOOK["hooks/dev-lead-hook.py + hooks/messages.py (Recovery, Gate, Inbox Drain, Alerts)"]
    end

    subgraph L3["Layer 3 - Ultra-Thin Panel Gateway (plugins/dev-lead-panel/sidecars/panel/)"]
        ROOT["server.mjs (Composition Root + Supervised Auto-Update Scheduler)"]
        HTTP["lib/http/ (router, api-handlers, update-handlers, security, sse, preload)"]
        INFRA["lib/infra/ (kernel-client, rev-watcher, transport, agentapi, updater-bridge, runtime-utils)"]
    end

    subgraph L4["Layer 4 - Modular Panel Frontend (Native Browser ESM + 10 CSS Modules)"]
        APP["app.js + 16 client/*.js (store, api, format, markdown, quicklook, render-*, keyboard, theme)"]
        CSS["styles/ (10 modular CSS files: tokens, topbar, layout, decision, composer, overview, ...)"]
    end

    subgraph L5["Engineering Guardrails & Dual-Page Site"]
        STD["scripts/check-standards.py (+ standards_git, standards_repo) + .githooks/ + CI"]
        SITE["scripts/build-site.py (docs/manual/ + site/src/ -> index.html + docs.html)"]
    end

    SKILL -. "Read SSOT anchor" .-> HOOK
    HARNESS --> HOOK
    HOOK --> CORE
    CORE <--> DB
    CORE --> PROJ
    ROOT --> HTTP
    ROOT --> INFRA
    HTTP --> INFRA
    INFRA -- "JSON RPC (core/cli.py)" --> CORE
    INFRA -. "Watch .rev & preferences.md" .-> DB
    APP --> HTTP
    CSS --> APP
    STD -. "Verify versions, SSOT, <=500 lines, commits, branches" .-> SKILL
    STD -. "Verify 3-way version sync" .-> ROOT
```

### 各层职责与依赖边界

#### Layer 1 · SQLite WAL 单一内核与协议 SSOT（`core/` + `skills/dev-lead/SKILL.md`）

- **单一事务内核（`~/.local/share/dev-lead/dev-lead.db`）**：
  - 使用 Python 3.12 标准库 `sqlite3`（WAL 模式、`busy_timeout`、`0600` 权限）统一持久化 7 张核心表：`instances`（实例元信息、职责名片与 `.owner` 归属）、`tasks`（进行中/已完成任务、依赖链、`started_at_ms` 与活跃部分唯一索引 `UNIQUE(ext_ref) WHERE status = 'active'`）、`decisions`（待拍板/已拍板、稍后处理 `snoozed_until_ms` 与待消化 `pending_ack_json`）、`inbox`（跨端拍板与总管派单队列）、`events`（毫秒级不可变审计表）、`session_bindings`（跨端会话绑定与一次性名牌状态）与 `meta_kv`（Schema 版本与迁移标记）。
  - **唯一写入口（`core/cli.py` + `core/cli_handlers.py`）**：提供纯标准库 JSON RPC CLI（`migrate`、`decisions-snapshot`、`overview-snapshot`、`decision-submit`、`decision-snooze`、`pending-ack-clear`、`instance`、`task`、`decision`、`intake`、`handoff`、`dispatch`、`inbox-drain`、`events`、`gate`），所有外部写操作均走 SQLite 事务。
  - **幂等无损迁移（`core/migration.py` + `core/legacy_parser.py`）**：首次启动自动检测并导入 v0.4.0 散落文件（`<name>/state.md`、`.owner`、`.owner.json`、`.snooze.json`、`.pending-ack.json`、`inbox.jsonl`、`events.jsonl`、`.sessions/*`），写下 `meta_kv['migrated_v04'] = '1'`，保留全部原始文件不删除，重复运行幂等无副作用。
- **单向只读投影与人类资产分层（`core/projection.py`）**：
  - 每次内核事务提交后自动原子写入带 `<!-- dev-lead:projection:readonly -->` 标记的 `<name>/state.md`（供人类速览和低 Token 恢复）并推进单文件变更信号 `.rev`。
  - 人类手写长期偏好 `preferences.md` 与长文本证据 `reports/<id>.md`、`reports/<id>.summary.md` 继续保持纯 Markdown 文件，不塞入数据库。
- **领域计算单一实现**：
  - `core/watchdog.py`：唯一的 5 态任务健康引擎（`ready_to_collect`、`blocked`、`next_ready`、`stalled`、`active`），供 Hook 恢复对账与面板在途总览共同复用。
  - `core/router.py` + `core/directory.py`：零 Token 确定性路由打分（仓库路径 `+50`、实例名 `+25`、关键词 `+20`/项、范围词片 `+10`/项最多 3 项）、Single Ingress 幂等入库（`intake`）、事务级显式移交（`handoff`）、总管跨实例派单（`dispatch`）以及 L1/L2 渐进式名录生成。
  - `core/snapshots.py`：纯只读 JSON 快照构建器（不触发磁盘写盘），直接输出与面板前端兼容的 `/api/decisions` 与 `/api/overview` 数据结构。
- **`PreToolUse` 运行时硬闸门（`core/gate.py`）**：
  - 在工具执行前同步判定 4 条不可绕过红线：
    1. `owner_mismatch`：当前会话已失去绑定实例归属权时，拒绝一切写操作与派单工具；
    2. `readonly_projection`：拒绝直接修改 `dev-lead.db` 或带只读投影标记/由 DB 托管的 `<lead>/state.md`，提示改用 `core/cli.py`；
    3. `cross_lead_boundary`：拒绝跨大管家目录读写其他实例目录（始终放行 `preferences.md`，总管 `role=meta` 允许只读其他大管家的 `reports/*.summary.md`）；
    4. `ext_ref_collision`：派单或写操作命中已被其他大管家活跃持有的外部单号（如 `#1042`、`PROJ-123`）时直接阻断，并给出精确的 `core/cli.py handoff` 命令。
- **压缩恢复规则 SSOT**：
  - `skills/dev-lead/SKILL.md` 中的 `<!-- dev-lead:recovery-rules:start --> ... <!-- dev-lead:recovery-rules:end -->` 与 `hooks/dev-lead-hook.py` 的 `FALLBACK_RECOVERY_RULES` 逐条一致，由 `scripts/check-standards.py --ssot` 强制门禁。

#### Layer 2 · 插件化 Harness 层与极薄 Hook（`plugins/harnesses/` + `hooks/`）

- **插件注册表（`plugins/harnesses/`）**：
  - `base.py` 定义 `HarnessPlugin` 抽象基类、`NormalizedEvent`（完整保留 `tool_name` / `tool_input`）与 `HookAction`；
  - `antigravity.py`、`claude.py`、`codex.py`、`cursor.py` 各自封装原生事件归一化、增量 transcript/rollout 日志扫描、能力声明（`supports_katex` / `supports_user_markdown`）与响应格式化；
  - `registry.py` 提供 `register_plugin` / `detect_plugin` 注册机制，新增客户端只需注册插件，核心 Hook 零 `if/else` 特判。
- **极薄生命周期 Hook（`hooks/dev-lead-hook.py` + `hooks/messages.py`）**：
  - 全部持久化状态、对账、路由与门禁均委托给 `core/`；自身维持 `< 5s` 极速预算，除 `core/gate.py` 显式策略 `DENY` 外全程 **Fail-Open**。
  - 负责首次触发自动无损迁移、压缩/换窗恢复锚点注入、SQLite `inbox` 原子排空、一次性会话名牌确认（仅凭 DB `renamed_for` 或真实标题匹配确认）与上下文 Token 水位提醒。

#### Layer 3 · 极薄 Panel HTTP/SSE 网关（`plugins/dev-lead-panel/sidecars/panel/`）

可通过 Antigravity Sidecar 托管启动，或由 `scripts/dev-lead-panel.sh` 以独立本机服务方式运行（随机或指定 `127.0.0.1` 端口 + 自动生成 24 字节随机 Token + 原子写 `.panel-url`）。

- **组合根（`server.mjs`）**：启动前调用 `kernelClient.ensureMigratedIfLegacy()` 保证老数据自动无损迁入 `dev-lead.db`，随后装配路由、SSE Hub、`.rev` 监听器与托管更新调度器。
- **HTTP 层（`lib/http/`）**：
  - `router.mjs`：声明式路由分发、严格静态白名单托管（含 `styles/*.css` 10 份与 `client/*.js` 16 份）、`/api/file` 内核白名单代理与 `/health`。
  - `api-handlers.mjs` & `update-handlers.mjs`：极薄请求处理器，所有快照查询与状态写入通过 `kernel-client.mjs` 转发给 `core/cli.py`；拍板接口保留 5 秒内存去重锁。
  - `security.mjs`、`sse.mjs`、`preload.mjs`：Header / `HttpOnly; SameSite=Strict` Cookie / Query 常量时间鉴权、独立浏览器顶级导航 `302` 去除 `?token=`、`/api/file` 严格白名单 + `realpathSync` 防符号链接逃逸 + `nosniff` + SVG `sandbox` CSP + Range `206` 安全流式传输、SSE 心跳广播（`state_changed` 与 `update_available`）。
- **Infra 层（`lib/infra/`）**：
  - `kernel-client.mjs`：唯一跨语言边界，封装 `python3 core/cli.py` 子进程 JSON RPC 调用，严格区分只读查询与事务写入。
  - `rev-watcher.mjs`：单文件监听 `<devLeadHome>` 根目录下的 `.rev` 与 `preferences.md`（80ms 防抖 + 2 秒低频 `unref()` 兜底轮询），SQLite WAL/SHM、`.panel-url` 等无关写入零回声。
  - `transport.mjs` + `agentapi.mjs`：多端异步非阻塞投递——Antigravity 默认走 `agentapi`（失败时默认自动降级写入 SQLite `inbox`，设 `DEV_LEAD_INBOX_FALLBACK=0` 可关闭降级）；Claude Code / Codex / Cursor 先原子写入 SQLite `inbox`，Claude / Codex 开启 `DEV_LEAD_CLAUDE_CLI_DISPATCH=1` / `DEV_LEAD_CODEX_CLI_DISPATCH=1` 时通过 `spawn(..., { detached: true, stdio: 'ignore' }).unref()` 非阻塞唤醒，绝不阻塞 HTTP 响应或误杀运行中 CLI。
  - `updater-bridge.mjs`：直接桥接根目录 `update.sh --json`（彻底消除原 1,400 行重复更新逻辑），严格禁止在独立模式下自杀退出，仅在 Antigravity Sidecar 托管模式（`restart_policy: always`）下执行优雅热重启。

#### Layer 4 · 模块化面板前端（原生浏览器 ESM + 10 份 CSS 模块）

- **样式层（`styles/`，共 10 份独立 CSS 模块，均 ≤ 360 行）**：`tokens.css`、`topbar.css`、`popovers.css`、`layout.css`、`quicklook.css`、`decision.css`、`composer.css`、`feedback.css`、`overview.css`、`overview-details.css`。
- **逻辑与视图层（`app.js` + `client/` 16 份原生 ESM）**：
  - 纯数据与工具：`store.js`、`format.js`、`markdown.js`、`theme.js`（由 `node --test tests/test_frontend.mjs` 完整覆盖）；
  - 传输与交互：`api.js`（鉴权、SSE 监听 `state_changed` / `decisions_updated` / `update_available`、`keepalive` 卸载刷出）、`keyboard.js`、`popovers.js`、`theme-sync.js`、`update-controller.js`；
  - 渲染拆分：`renderer.js`、`render-shared.js`、`render-chrome.js`、`render-queue.js`、`render-decision.js`、`render-overview.js`、`quicklook.js`。
  - 完整保留宽屏三栏（`≥ 1180px`）/ 中宽双栏（`900–1179px`）/ 窄侧栏（`< 900px`）响应式布局、可视化图片缩略图、推荐项一键「直接发」、5 秒真撤销与深浅双主题。

#### Layer 5 · 工程门禁与双页官网编译器（`scripts/` + `.githooks/` + CI）

- **`scripts/check-standards.py`（配合 `standards_git.py`、`standards_repo.py`）**：零依赖校验提交格式、分支名、三处版本号同步、发布 tag、`SKILL.md`↔Hook SSOT、暂存区卫生以及全仓源码 **≤ 500 行硬上限**（`LEGACY_LINE_LIMITS = {}`，零历史豁免）。
- **`scripts/build-site.py`**：基于 `docs/manual/` 与 `site/src/` 零依赖编译双页静态官网——输出产品介绍与互动演练页 `site/dist/index.html`、6 章全文搜索说明书站 `site/dist/docs.html` 与 `.nojekyll`。

---

## 2. 核心时序：拍板投递、SQLite 事务提交与 `.rev` 实时同步

```mermaid
sequenceDiagram
    participant U as User (Panel UI)
    participant GW as Thin Node Gateway (api-handlers + transport)
    participant KC as Core Kernel CLI (core/cli.py)
    participant DB as dev-lead.db (SQLite WAL) & .rev
    participant AGY as Antigravity agentapi / Detached CLI
    participant HK as Hook (dev-lead-hook.py + plugins/harnesses)
    participant A as Dev Lead Agent

    U->>U: 点击「直接发」或发送决定 (5s 真撤销窗口, 150ms 切下一条)
    Note over U: 若 5s 内关闭页面, pagehide 触发 keepalive 立即刷出
    U->>GW: POST /api/decide (Token 校验 + 5s 去重锁)
    alt Antigravity 实例 (默认 agentapi)
        GW->>AGY: agentapi send-message --as-user "[拍板 ...]"
        AGY-->>GW: 200 OK (失败时默认自动降级写入 SQLite inbox)
        GW->>KC: core/cli.py decision-submit (记 pending_ack + events)
    else Claude Code / Codex / Cursor 实例
        GW->>KC: core/cli.py decision-submit --enqueue-inbox
        opt 开启 CLI 唤醒开关
            GW-)AGY: detached unref() 轻量唤醒 (不阻塞 HTTP)
        end
    end
    KC->>DB: 单事务写 pending_ack / inbox / events + 投影 state.md + 推进 .rev
    GW-->>U: 200 OK + SSE state_changed
    Note over HK,DB: 目标大管家下轮触发 Hook
    HK->>DB: core.drain_inbox() 原子排空未消费消息并写审计
    HK-->>A: 注入 "[dev-lead 面板待执行拍板]" (或 "[dev-lead 总管派单]")
    A->>KC: core/cli.py decision resolve (执行决定并结单)
    KC->>DB: 事务更新 decisions + 刷新只读 state.md + 推进 .rev
    DB-->>GW: rev-watcher 80ms 防抖推送 SSE state_changed
    U->>GW: GET /api/decisions -> core/cli.py decisions-snapshot
    GW-->>U: 返回最新队列 (pending_ack 自动清零)
```

---

## 3. 核心数据流：Watchdog 5 态引擎与 `PreToolUse` 四类硬闸门

```mermaid
flowchart LR
    subgraph WD["Single Watchdog Engine (core/watchdog.py)"]
        IN["SQLite tasks (active, started_at_ms, depends_on)"] --> EVAL["reconcile_instance_health()"]
        REP["reports/*.summary.md"] --> EVAL
        EVAL --> S1["ready_to_collect (简报已落盘待收菜)"]
        EVAL --> S2["blocked (前置未清)"]
        EVAL --> S3["next_ready (前置已清待启动)"]
        EVAL --> S4["stalled (超时无简报)"]
        EVAL --> S5["active (正常推进)"]
    end

    subgraph GATE["PreToolUse Hard Gates (core/gate.py)"]
        TI["NormalizedEvent (tool_name, tool_input)"] --> G1["1. owner_mismatch (旧会话失权拦截)"]
        TI --> G2["2. readonly_projection (禁改 dev-lead.db / state.md)"]
        TI --> G3["3. cross_lead_boundary (禁跨管家读写)"]
        TI --> G4["4. ext_ref_collision (禁重复接手活跃单号 -> 提示 handoff)"]
    end
```

---

## 4. 关键架构取舍说明

| 议题 | 设计选择 | 理由 |
|---|---|---|
| **单一真相存储介质** | Python 标准库 `sqlite3`（WAL + `busy_timeout` + `0600`）单文件 `dev-lead.db` + 自动单向只读投影 `state.md` | 彻底消除 12 份散落文件与 3 套跨语言正则解析器带来的并发丢单与语义漂移，同时保留人类可读、低 Token 恢复的 `state.md` 视图与可自由手改的 `preferences.md`。 |
| **跨进程防撞单与越界治理** | 数据库部分唯一索引 `UNIQUE(ext_ref) WHERE status='active'` + `PreToolUse` 四类硬闸门（`core/gate.py`） | 把防撞单、旧会话写保护、只读投影保护和跨实例隔离做成运行期强制不变量，替代靠 Prompt 约定和事后告警的脆弱方案。 |
| **Node 与 Python 职责边界** | 所有领域逻辑与持久化收敛在 `core/`，Node Sidecar 仅做 HTTP/SSE/静态托管与 `.rev` 监听 | 避免 Node 20 无内置 SQLite 及跨语言双写漂移，面板后端净删 3,416 行且零外部依赖。 |
| **多端唤醒与可靠性解耦** | 拍板先原子落盘 SQLite `inbox`，再以 `detached + unref()` 非阻塞唤醒外部 CLI | HTTP 接口毫秒级返回，不会因 CLI 卡住而超时误杀，就算唤醒失败大管家下轮也能通过 Hook 零丢失消费。 |
| **自动更新复用与独立模式安全** | `updater-bridge.mjs` 直接调用 `update.sh --json`，仅在 Sidecar 托管模式允许优雅重启 | 消除 1,400 行双语言重复更新器，保证独立浏览器模式 `dev-lead-panel.sh` 下更新后绝不自杀停服。 |
| **零历史技术债基线** | `LEGACY_LINE_LIMITS = {}` + 全仓源码（含 `core/`、`plugins/harnesses/`、`scripts/`、面板前后端）严格 ≤ 500 行 | 通过分层拆分与插件注册消除全部 12 份历史巨石文件，后续新增代码必须持续遵守 ≤ 500 行上限。 |
