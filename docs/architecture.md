# Architecture & Design Rationale

`dev-lead`（`v0.4.0`）坚持 **零外部运行时依赖**（仅使用 Python 3.12 标准库、Node.js 20+ 原生 ESM 与浏览器原生 ESM/CSS），通过清晰的四层运行时架构外加一层机器可执行的工程校验体系，严格隔离“协议与单一事实源、多端生命周期 Hook 与注册表、本地面板后端、面板前端、仓库工程纪律”。

---

## 1. 总体四层架构与数据流

```mermaid
flowchart TB
    subgraph L1["Layer 1 - Protocol & Persistent State"]
        SKILL["skills/dev-lead/SKILL.md (SSOT Recovery Rules + Multi-Harness Mapping)"]
        STATE["~/.local/share/dev-lead/ (preferences.md, registry.json, .install-meta.json, .snooze.json, .pending-ack.json)"]
        INST["Per-Instance Dir (state.md, .owner, .owner.json, inbox.jsonl, events.jsonl, reports/)"]
    end

    subgraph L2["Layer 2 - Multi-Harness Hook & Registry Runtime (Python Stdlib)"]
        ADAPTER["hooks/harness_adapters.py (Antigravity / Claude / Codex / Cursor)"]
        HOOK["hooks/dev-lead-hook.py (Recovery, Owner Lock, Inbox Drain, Watchdog Alerts)"]
        REG["hooks/registry.py (L1/L2/L3 Progressive Registry + Route + Meta Dispatch CLI)"]
    end

    subgraph L3["Layer 3 - Panel Backend (plugins/dev-lead-panel/sidecars/panel/)"]
        ROOT["server.mjs (Composition Root + Auto-Update Scheduler)"]
        HTTP["lib/http/ (router.mjs, security.mjs, sse.mjs, preload.mjs)"]
        DOMAIN["lib/domain/ (parser.mjs, watchdog.mjs, decisions-service.mjs)"]
        INFRA["lib/infra/ (fs-store.mjs, watcher.mjs, harness-transport.mjs, agentapi.mjs, audit-log.mjs, updater.mjs)"]
    end

    subgraph L4["Layer 4 - Panel Frontend (Native Browser ESM)"]
        APP["app.js (Controller, Theme Sync, Hot-Update Poll, Keyboard Flow)"]
        VIEW["client/renderer.js + client/quicklook.js (Wide 3-Col & Narrow Dual Layouts)"]
        STORE["client/store.js + client/format.js (Pure State, Badges, Safe Markdown)"]
        API["client/api.js (Auth, Keepalive Flush, SSE Reconnect)"]
    end

    subgraph L5["Engineering Guardrails"]
        STD["scripts/check-standards.py + .githooks/ (commit-msg, pre-push) + CI"]
    end

    SKILL -. "Read SSOT anchor" .-> HOOK
    ADAPTER --> HOOK
    HOOK <--> REG
    HOOK <--> STATE
    HOOK <--> INST
    REG <--> STATE
    REG --> INST
    ROOT --> HTTP
    ROOT --> INFRA
    HTTP --> DOMAIN
    HTTP --> INFRA
    DOMAIN --> INFRA
    INFRA <--> STATE
    INFRA <--> INST
    APP --> VIEW
    APP --> STORE
    APP --> API
    API <--> HTTP
    STD -. "Verify versions, SSOT, commits, branches" .-> SKILL
    STD -. "Verify version sync" .-> ROOT
```

### 各层职责与依赖边界

#### Layer 1 · Protocol & SSOT 层（`skills/dev-lead/SKILL.md` + `~/.local/share/dev-lead/`）

- **单一事实源（SSOT）**：
  - `SKILL.md` 中 `<!-- dev-lead:recovery-rules:start --> ... <!-- dev-lead:recovery-rules:end -->` 区块是压缩恢复核心规则的唯一事实源；`hooks/dev-lead-hook.py` 运行时动态提取该区块，并保留与之一致的 `FALLBACK_RECOVERY_RULES` 兜底常量（由 `scripts/check-standards.py --ssot` 强校验同步）。
  - 每个实例的 `<name>/state.md` 是业务活状态与职责声明的唯一事实源；全局 `registry.json`、`.snooze.json`、`.pending-ack.json`、`.update-check.json` 均为派生缓存或面板辅助状态，**绝不破坏性改写 `state.md`**。
- **跨端持久化布局**：
  - 全局文件：`preferences.md`、`registry.json`（`0600`）、`.install-meta.json`（`0600`）、`.update-check.json`（`0600`）、`.panel-url`（`0600`）、`.snooze.json`、`.pending-ack.json`；
  - 会话级绑定：Antigravity 使用 `<artifactDirectoryPath>/scratch/.dev-lead` 与 `.dev-lead-hook-state.json`；Claude Code / Codex / Cursor 统一落在 `~/.local/share/dev-lead/.sessions/<harness>/<safeSessionKey>/`；
  - 实例目录 `<name>/`：`state.md`、`.owner`（1 行兼容格式）、`.owner.json`（`{ conversationId, harness, cwd, updatedAt }`）、`inbox.jsonl`（跨端拍板与总管派单队列）、`events.jsonl`（只追加不可变审计底账，`0600`）、`reports/<id>.md` 与 `reports/<id>.summary.md`。

#### Layer 2 · Multi-Harness Hook & Registry 运行时（`hooks/`）

- **多 Harness 适配器层（`hooks/harness_adapters.py`）**：
  - 定义抽象基类 `HarnessAdapter` 及 `AntigravityAdapter`、`ClaudeCodeAdapter`、`CodexAdapter`、`CursorAdapter` 四个实现，把各客户端差异统一归一为 `NormalizedEvent`（`pre_turn` / `pre_tool` / `post_compact` / `ignore`）与 `HookAction`（`inject_messages` / `user_notices` / `deny_reason`）。
  - **显式参数 + Schema 自动检测**：`install.sh` 为非 Antigravity 客户端注册带 `--harness claude|codex|cursor` 的命令；未传参数时按字段特征与环境变量（如 `CODEX_THREAD_ID`）自动识别，并优先保持 Antigravity 零回归。
  - **增量 JSONL 日志扫描**：`_read_incremental_jsonl` 仅按最后完整换行推进字节偏移（安全容忍半行写入），针对四端各自的 transcript/rollout 格式精准提取压缩检查点、最新用户输入与上下文 Token 水位。
  - **能力声明与自动降级**：通过 `supports_katex` 与 `supports_user_markdown` 标记驱动回复风格降级（非 Antigravity 自动把 `cat-latex` 降级为 `cat-plain`，并将上下文提醒改为 `additionalContext` / `additional_context` 文本注入）。
- **核心生命周期 Hook（`hooks/dev-lead-hook.py`）**：
  - 维持内部六段分层与 `< 5s` 极速启动预算，严格 **Fail-Open**（任何异常输出 `{}` 并返回 `0`，绝不阻塞宿主），采用 `fcntl` / `msvcrt` 跨平台文件锁与原子替换写盘。
  - 负责归属锁拦截（`pre_tool` 拦截已被新窗/异端接管的旧会话）、跨端 `inbox.jsonl` 原子排空与 ID 去重（`delivered_inbox_ids` 滑动窗口）、首轮/接管一次性会话名牌提示（`🐱 <name>`）、以及恢复/静默唤醒时的 Watchdog 三方对账提醒（`[任务对账告警]` / `[dev-lead 待收菜提醒]`）。
- **渐进式注册表与总管引擎（`hooks/registry.py`）**：
  - 实现 **L1 / L2 / L3 渐进式披露**：
    - **L1（轻索引与零 Token 路由）**：从所有 `<name>/state.md` 顶部容错解析 `角色：`（`lead` / `meta`）、`负责范围：`、`适用仓库：`（缺省回退 `## 环境与监听` 的 `工作目录：`）、`关键词：`，汇总待拍板/在途/告警计数与 `.owner.json` Harness，原子写入 `0600` 的 `registry.json`。`match_leads` 按确定性权重打分（目录匹配 `+50`、实例名 `+25`、关键词 `+20`/项、范围词片 `+10`/项最多 3 项），零模型开销完成精准路由推荐。
    - **L2（同级极简名录 & 总管全局名录）**：普通大管家恢复时仅附带其他大管家的 1 行极简名录（~20–30 tokens/个）防止职责串台；`role: meta` 总管恢复时注入含 `harness` 与 `告警` 计数的 `[总管全局名录（L1 渐进式注册表）]`，**严禁跨实例通读完整 `state.md`**。
    - **L3（单实例完整激活）**：仅对当前绑定或选定接管的单个实例加载完整 `state.md`。
  - 同时提供零依赖 CLI：`python3 hooks/registry.py list|route|dispatch`，其中 `dispatch` 在文件锁保护下把 `[总管派单]` 原子追加至目标 `<lead>/inbox.jsonl`（支持 `--task`、`--depends-on`），并同步写入 `<lead>/events.jsonl`（`type: "meta_dispatched"`）。

#### Layer 3 · Panel 后端三层（`plugins/dev-lead-panel/sidecars/panel/`）

可通过 Antigravity Sidecar 托管启动，或由 `scripts/dev-lead-panel.sh` 以独立本机服务方式启动（随机/指定 `127.0.0.1` 端口 + 自动生成 24 字节随机 Token + 原子写入 `.panel-url`）。

- **组合根（`server.mjs`）**：装配配置、SSE Hub、防抖目录监听、请求处理器与后台 `unref()` 自动更新调度器；实时统计活跃非 SSE HTTP 请求数作为更新繁忙守卫，确保不打断正在处理的请求。
- **Domain 层（`lib/domain/`，纯领域逻辑）**：
  - `parser.mjs`：宽容 Markdown 解析器，覆盖 `## 待拍板`（有序/无序列表、历史格式、去重 `decisionId`、收敛 Issue URL、`★` 推荐项、证据路径）、`## 环境与监听`、`## 进行中`（`agent=`、`[flash]`、`started:`、`after:`/`blocked-by:`）、顶部 `角色：` 与 `负责范围：`。
  - `watchdog.mjs`：纯领域 5 态任务健康对账引擎（`reconcileInstanceHealth`），综合 `## 进行中`、磁盘 `reports/*.summary.md`、前置依赖集合与耗时（`started:` 优先，缺失回退 `state.md` mtime，阈值 `DEV_LEAD_STALL_MINUTES` 默认 25 分钟），判定 `ready_to_collect`、`blocked`、`next_ready`、`stalled`、`active`，并产出告警列表与仅作信息提示的 `orphanSummaries`。
  - `decisions-service.mjs`：`buildDecisionsResponse`、`buildOverviewResponse`、`loadDevLeadState` 共享 Scope 解析与 `.owner.json` 归属/Harness 增强；在途总览汇总 Watchdog 健康摘要、最新 ≤ 4 条简报（含详报探测）及最新 ≤ 6 条审计事件。
- **Infra 层（`lib/infra/`，副作用与外部边界）**：
  - `fs-store.mjs`：原子 `0600` 写入、`.owner`/`.owner.json` 读取、`inbox.jsonl` 追加、`.snooze.json` 与 `.pending-ack.json`（10 分钟 TTL + 自动核销）、`.panel-url` 管理与 `reports/*.summary.md` 扫描。
  - `harness-transport.mjs`：多端投递注册表 `TRANSPORT_REGISTRY`——Antigravity 默认走 `agentapi`（开启 `DEV_LEAD_INBOX_FALLBACK=1` 时失败自动降级 `inbox.jsonl`）；Claude Code / Codex 默认直写可靠 `inbox.jsonl`（开启 `DEV_LEAD_CLAUDE_CLI_DISPATCH=1` / `DEV_LEAD_CODEX_CLI_DISPATCH=1` 时先尝试 `--resume` / `exec resume`，失败自动降级 `inbox.jsonl`）；Cursor 直写 `inbox.jsonl`。
  - `audit-log.mjs`：`<lead>/events.jsonl` 只追加 `0600` 审计写入与反向倒序读取（尾部最多读 2MB、容忍坏行不崩溃，Fail-Open）。
  - `updater.mjs`：与根目录 `update.sh` 共享同一套安全护栏与 `.install-meta.json` 契约——解析更新模式（`DEV_LEAD_AUTO_UPDATE` > `preferences.md` > `notify`）、维护 `.update-check.json` 12 小时节流缓存、仅在干净受控主分支执行 `git fetch` + `git merge --ff-only`、检测复制安装模式下的本地插件漂移并按原参数重跑 `install.sh`、内置 `createAutoUpdateScheduler` 定时巡检与空闲自动热重启。
  - `watcher.mjs`：200ms 防抖目录监听（递归模式 + 完整的非递归实例/reports 子目录兜底与删除清理），显式忽略 `.panel-url`、`.snooze.json`、`.pending-ack.json`、`.install-meta.json`、`.update-check.json`、`registry.json`、`events.jsonl`、`inbox.jsonl`、`.lock` 与 `*.tmp`，彻底杜绝 SSE 回声风暴。
  - `agentapi.mjs`：封装 Antigravity Language Server 子进程调用与跨项目 `ANTIGRAVITY_PROJECT_ID` 对齐。
- **HTTP 层（`lib/http/`）**：
  - `security.mjs`：Header / `HttpOnly; SameSite=Strict` Cookie / Query 常量时间鉴权、独立浏览器顶级导航 `302` 去除 `?token=`、`/api/file` 严格白名单 + `realpathSync` 防符号链接逃逸 + `nosniff` + SVG `sandbox` CSP + Range `206` 错误安全流式传输。
  - `router.mjs`、`sse.mjs`、`preload.mjs`：声明式路由（含 `/health`、`/api/decisions`、`/api/overview`、`/api/decide`、`/api/snooze`、`/api/unsnooze`、`/api/pending-ack/clear`、`/api/update/status`、`/api/update/apply`、`/api/events`、`/api/file`、`/api/media`、`/api/state`、`/_sidecar/*`）、SSE 广播（`decisions_updated` 与 `update_available`）与宿主桥接脚本。

#### Layer 4 · Panel 前端分层（原生浏览器 ESM）

- **纯模块层（零 DOM 依赖，直接由 `node --test tests/test_frontend.mjs` 覆盖）**：
  - `client/store.js`：统一状态机，管理宿主 `sessionStorage`（按 `conversationId` 隔离）vs 独立浏览器 `localStorage` Scope 持久化、双主题偏好解析（`resolveEffectiveTheme`）、`viewMode`（`triage` / `overview`）、简报与审计折叠态、更新状态机、5 秒乐观撤销队列与服务端/本地在途合流。
  - `client/format.js`：HTML 转义与 XSS-safe Markdown 渲染、Watchdog 5 态徽章格式化、Harness 徽章、审计事件文案、更新菜单描述与等待/相对时间格式化。
- **传输层（`client/api.js`）**：封装 Token/Cookie 鉴权、独立浏览器地址栏 Token 兜底清理、`/api/decisions`、`/api/overview`、`/api/update/*`、`/health`、`keepalive: true` 卸载刷出及 SSE 双事件自动重连。
- **视图与交互层（`client/renderer.js` + `client/quicklook.js` + `app.js`）**：
  - **宽/窄响应式双布局**：
    - `≥ 1180px`（超宽屏）：三栏联动工作台（左侧常驻 Queue Rail + 中央决策主舞台 + 右侧 Quick Look）；
    - `900px–1179px`（中宽屏）：左侧 Queue Rail + 中央主舞台，打开右侧 Quick Look 时自动折叠 Queue Rail 并显出精简顶部队列条；
    - `< 900px`（窄侧栏）：顶部精简队列条 + 进度条 + 下拉快跳；Quick Look 以覆盖层动态挂载至 `#letter-stage` 或 `#overview-view` 并保持底部回复区常驻固定；切题时若右侧预览已开，自动平滑切换至新决策的首条可预览证据。
  - **核心体验细节**：可视化图片缩略图证据卡、垂直选项行 + 推荐项一键「直接发」、在途总览顶部健康胶囊 + Watchdog 徽章 + 折叠审计流转、以及更新后轮询 `/health`（检测断连或 PID 变化）自动无感刷新。

#### Engineering Guardrails（`scripts/check-standards.py` + `.githooks/` + CI）

- **`scripts/check-standards.py`**：零依赖仓库规范校验器，支持 `--commit-msg` / `--commit-text` / `--commit-range`（Conventional Commits、禁用占位标题与句末句号）、`--branch`（`<type>/<short-kebab-topic>`）、`--versions`（校验 `plugin.json`、`package.json`、`server.mjs` 三处 SemVer 严格一致）、`--ssot`（AST 解析 `FALLBACK_RECOVERY_RULES` 并与 `SKILL.md` 标记区间逐行比对）、`--all`。
- **本地 Git Hooks（`.githooks/`）**：`commit-msg` 拦截不合规提交信息；`pre-push` 运行 `--all` 并阻止删除或非 fast-forward 强推 `main` / `master`。
- **GitHub Actions（`.github/workflows/ci.yml`）**：在 Python 3.12 + Node 22 环境执行规范校验、Shell 语法检查、JSON 清单校验与全量 Python/Node 测试套件。

---

## 2. 核心时序：多端拍板投递、审计与自愈核销

```mermaid
sequenceDiagram
    participant U as User (Panel UI)
    participant S as Panel Backend (router + transport)
    participant AGY as Antigravity agentapi
    participant IBX as inbox.jsonl & events.jsonl
    participant HK as Multi-Harness Hook (dev-lead-hook.py)
    participant A as Dev Lead Agent
    participant FS as state.md & .pending-ack.json

    U->>U: 点击「直接发」或发送决定 (5s 真撤销窗口, 150ms 切下一条)
    Note over U: 若 5s 内关闭页面, pagehide 触发 keepalive 立即刷出
    U->>S: POST /api/decide (校验 Token + 5s 去重锁 + 读取 .owner.json)
    alt Antigravity 实例 (默认 agentapi)
        S->>AGY: agentapi send-message --as-user "[拍板 ...]"
        AGY-->>S: 200 OK (若失败且开启 DEV_LEAD_INBOX_FALLBACK=1 则降级写 inbox.jsonl)
    else Claude Code / Codex / Cursor 实例
        S->>IBX: 原子追加至 {lead}/inbox.jsonl (可选 CLI resume 失败自动降级)
    end
    S->>FS: 写入 .pending-ack.json (TTL 10m) & 清理 .snooze.json
    S->>IBX: 追加 decision_sent 审计记录至 {lead}/events.jsonl (0600)
    S-->>U: 200 OK + SSE decisions_updated(reason=decide)
    Note over HK,IBX: 非 Antigravity 端下轮触发 PreTurn Hook
    HK->>IBX: consume_inbox 原子排空并按 ID 去重
    HK-->>A: 注入 "[dev-lead 面板待执行拍板]" (或 "[dev-lead 总管派单]")
    A->>FS: 执行决策并从 state.md ## 待拍板 移除该条
    FS-->>S: watcher 200ms 防抖推送 SSE decisions_updated(reason=fs)
    U->>S: GET /api/decisions
    S->>FS: reconcilePendingAckMap 自动核销已移除条目
    S-->>U: 返回最新队列 (inFlightCount 归零)
```

---

## 3. 核心数据流：Watchdog 5 态健康评估与安全自动更新

```mermaid
flowchart LR
    subgraph WD["Watchdog 5-State Health Engine"]
        IN["state.md ## 进行中 (started:, after:, agent=)"] --> EVAL["watchdog.mjs / hook reconcile"]
        REP["reports/*.summary.md"] --> EVAL
        EVAL --> S1["ready_to_collect (简报已落盘待收菜)"]
        EVAL --> S2["blocked (前置未清)"]
        EVAL --> S3["next_ready (前置已清待启动)"]
        EVAL --> S4["stalled (超时无简报)"]
        EVAL --> S5["active (正常推进)"]
    end

    subgraph UPD["Auto-Update & Drift Guardrails"]
        META[".install-meta.json (repoDir, harnesses, linkPlugin)"] --> CHK["updater.mjs / update.sh"]
        PREF["DEV_LEAD_AUTO_UPDATE > preferences.md > notify"] --> CHK
        CHK --> GUARD["Allowed main/master + Clean Tree + merge --ff-only"]
        GUARD --> SYNC["Re-run install.sh + SSE update_available + /health PID Poll Reload"]
    end
```

---

## 4. 关键合理性设计决策

| 议题 | 设计选择 | 合理性说明 |
|---|---|---|
| **多端统一状态 vs 协议差异** | `hooks/harness_adapters.py` 归一化 Hook 协议；`lib/infra/harness-transport.mjs` 归一化面板投递；`.owner.json` 记录当前活跃 Harness | 核心逻辑（恢复、归属锁、对账、注册表、决策队列）只需维护一套，新增或适配客户端不影响其余 Harness，且支持跨端无缝接管同一实例。 |
| **拍板“等待消化”的跨刷新一致性** | 服务端持久化 `.pending-ack.json`（10 分钟 TTL + 自动核销）+ `POST /api/pending-ack/clear` | 保持 Agent 拥有 `state.md` 唯一写权避免并发覆盖，同时解决刷新/多窗重复提交问题；大管家删除 `state.md` 条目即自动核销，卡住时支持一键「放回队列」并记入 `events.jsonl`。 |
| **5 秒真撤销与关闭页面丢单矛盾** | 前端 5 秒撤销窗口（支持 `Z` 撤销与推荐项一键「直接发」）；`pagehide` 用 `fetch(..., { keepalive: true })` 刷出 | 兼顾极速单手/键盘 Triage 容错与零丢失，不依赖 Webview 常忽略的 `beforeunload` 阻塞弹窗。 |
| **防丢任务不引入重型后台守护进程** | 纯函数 `watchdog.mjs` 驱动面板实时评估 + `dev-lead-hook.py` 在恢复/唤醒时轻量对账 + `events.jsonl` 不可变审计 | 零常驻进程负担，却同时提供“UI 健康雷达”与“Hook 强制三方对账”双重兜底；`started:` 精确追踪单任务耗时，避免同文件其他修改掩盖停滞。 |
| **多实例规模化后的上下文膨胀** | L1 轻索引 `registry.json`（派生缓存）+ 零 Token 确定性路由 + L2 单行名录 + `--role meta` 总管通过 `inbox.jsonl` 派单 | 即使同时运行十余个大管家，路由阶段零 Token 消耗，活跃会话与总管都不必通读其他实例 `state.md`，兼顾低上下文开销与清晰职责隔离。 |
| **自动更新的安全性与零中断体验** | 强护栏（仅允许受控主分支、工作区必须干净、仅执行 `merge --ff-only`）+ 12 小时 `.update-check.json` 节流 + 繁忙请求守卫 + 前端 `/health` PID 轮询自动刷新 | 杜绝强拉覆盖开发者本地未提交修改，同时在 `notify` / `auto` 模式下自动修复复制安装的插件漂移并平滑热更新。 |
| **双入口 Scope 与主题记忆隔离** | 宿主侧边栏 Scope 按 `conversationId` 存 `sessionStorage`、主题 100% 跟随宿主；独立浏览器 Scope/主题存 `localStorage`，并支持 `?theme=dark\|light` | 保证“侧边栏聚焦当前对话且贴合宿主外观、独立工作台聚合全局且可自由切主题”的直觉互不干扰。 |
| **安全边界与防回声加固** | 独立浏览器 `GET /?token=...` 下发 `HttpOnly; SameSite=Strict` Cookie 并 `302` 清洗 URL；`/api/file` 白名单 + `realpathSync` + `nosniff` + SVG `sandbox` CSP；Watcher 过滤内部文件 | 避免 Token 滞留历史/Referer、杜绝 SVG 同源脚本执行与路径逃逸，并防止写入审计/元信息文件触发 SSE 死循环。 |
| **零依赖工程纪律机器可执行化** | `scripts/check-standards.py` + `.githooks/` + GitHub Actions CI | 用 Python 标准库把提交格式、分支命名、三处版本号与 `SKILL.md`↔Hook SSOT 一致性固化为本地和云端强制门禁，消除人工遗漏。 |
