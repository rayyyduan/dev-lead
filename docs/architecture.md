# Architecture & Design Rationale

`dev-lead`（`v0.0.1`）坚持 **零外部运行时依赖**（仅使用 Python 3.12 标准库含 `sqlite3` 与 FTS5、Node.js 20+ 内置模块、Go 标准库可选原生 Hook 与浏览器原生 ESM/CSS），采用 **五层工业化控制面 + 微内核插件** 架构，把「SQLite WAL 硬内核与结构化记忆、常驻 UDS 热路径服务与 Go 原生 Hook、私有协调 Hub 与隐私分域、极薄 Node HTTP/SSE 网关、桌面三栏与手机 4 区 PWA 前端、仓库工程门禁」彻底解耦，全仓源码文件全部控制在 **≤ 1000 行**（零历史豁免），13 份内置与示范插件清单全部通过机器校验。

---

## 1. 总体分层架构与单向依赖

```mermaid
flowchart TB
    subgraph L1["Layer 1 - Industrial Hard Kernel (Schema v5), UDS Service, Hub & Memory (core/ + skills/)"]
        SKILL["skills/dev-lead/SKILL.md (SSOT Recovery Rules)"]
        DB["~/.local/share/dev-lead/dev-lead.db (Core + Hard Kernel + memories/FTS5 + 4 Plugin Tables, 0600) + .rev + dev-lead.sock"]
        PROJ["Readonly <name>/state.md + preferences.md + local.md + repo .dev-lead*.md + reports/*.md"]
        CORE["core/ (schema, store*, verification, service, mcp_server, sessions_pa, context_builder, policy, hub, outbox_sync, memory, gate, cli.py)"]
        PHOST["core/plugins/ (compat, manifest, store, registry, lifecycle, runner, effects, pump, ui_slots, sync_config, sync_runner, doctor)"]
    end

    subgraph L2["Layer 2 - Builtin/User/Workspace Plugins & Thin Hook"]
        PLUGINS["plugins/builtin/ (12 builtin plugins incl. sync-github/s3/webdav) + $DEV_LEAD_HOME/plugins/ + .dev-lead/plugins/"]
        HARNESS["plugins/harnesses/ (Compat Facade + loader, spec_reader, hook_config, installer)"]
        HOOK["hooks/dev-lead-hook.py + layer_sync.py + messages.py (Recovery, 4-Key Layer Sync, Gate, Inbox Drain, Plugin Alerts)"]
    end

    subgraph L3["Layer 3 - Ultra-Thin Panel Gateway (plugins/dev-lead-panel/sidecars/panel/)"]
        ROOT["server.mjs (Composition Root + Supervised Auto-Update Scheduler)"]
        HTTP["lib/http/ (router, api-handlers, plugin-handlers, update-handlers, security, sse, preload)"]
        INFRA["lib/infra/ (kernel-client, rev-watcher, transport, agentapi, updater-bridge, runtime-utils)"]
    end

    subgraph L4["Layer 4 - Modular Panel Frontend & 4-Slot Controlled SDUI (17 ESM + 11 CSS)"]
        APP["app.js + 17 client/*.js (incl. render-plugin-slots.js: 4 slots, 6 v1 primitives, unknown-kind fallback)"]
        CSS["styles/ (11 modular CSS files, incl. plugin-slots.css reusing tokens.css)"]
    end

    subgraph L5["Engineering Guardrails & Dual-Page Site"]
        STD["scripts/check-standards.py (+ standards_git, standards_repo, standards_plugins) + .githooks/ + CI"]
        SITE["scripts/build-site.py (docs/manual/ + site/src/ -> index.html + docs.html)"]
    end

    SKILL -. "Read SSOT anchor" .-> HOOK
    PLUGINS --> HARNESS
    PLUGINS --> PHOST
    HARNESS --> HOOK
    HOOK --> CORE
    CORE <--> PHOST
    CORE <--> DB
    PHOST <--> DB
    CORE --> PROJ
    ROOT --> HTTP
    ROOT --> INFRA
    HTTP --> INFRA
    INFRA -- "JSON RPC (core/cli.py)" --> CORE
    INFRA -. "Watch .rev, preferences.md & local.md" .-> DB
    APP --> HTTP
    CSS --> APP
    STD -. "Verify versions, SSOT, <=1000 lines, 13 manifests" .-> SKILL
    STD -. "Verify 4-way version sync" .-> ROOT
```

### 各层职责与依赖边界

#### Layer 1 · SQLite WAL 微内核、插件宿主与协议 SSOT（`core/` + `core/plugins/` + `skills/dev-lead/SKILL.md`）

- **单一事务硬内核与 Schema v5 双向兼容（`~/.local/share/dev-lead/dev-lead.db`）**：
  - 使用 Python 3.12 标准库 `sqlite3`（WAL 模式、`busy_timeout`、`0600` 权限）持久化核心 7 表、硬内核 5 表（`task_runs`/`evidences`/`leases`/`decision_deliveries`/`outbox_events`，支持 10 态任务生命周期、单调递增 `Lease(epoch)`、工作区指纹证据门禁与双态拍板投递）、结构化长期记忆与 FTS5 索引（`memories` 强制非空 `source_ref` + `memories_fts` CJK bigram/EN 混合检索）以及 4 张插件隔离表；`state.md` 与 `.rev` 投影统一移至 `COMMIT` 后执行。
  - Schema v1 → v5（`SCHEMA_VERSION = 5`、`MIN_READER_SCHEMA_VERSION = 1`）按顺序幂等迁移：升级前通过 SQLite `conn.backup()` 自动生成 `0600` 热备 `dev-lead.db.bak-v<old>`；`open_db()` 检查 `meta_kv['min_reader_schema_version']`，兼容时放行旧内核安全读写核心表且不篡改 `user_version`，不兼容时 Fail-Closed 抛出 `SchemaVersionError`。
- **本地零外依 MCP Server 与统一会话全景 PA（`core/mcp_server.py`、`core/mcp_tools.py`、`core/sessions_pa.py`）**：
  - `core/mcp_server.py` 实现纯标准库 JSON-RPC 2.0 over stdio（自适应 NDJSON 与 `Content-Length` 帧，协商 `2024-11-05` / `2025-03-26` / `2025-06-18`），暴露 10 个强 Schema 工具（`devlead_*`）与 2 个原生资源（`devlead://overview`、`devlead://lead/{lead}/context`）；DB 读写优先复用本地 UDS `dev-lead-service`，停服自动无缝直调 `core/`。
  - `core/sessions_pa.py` 通过 `urllib.request` 直连 Antigravity Connect HTTP+JSON `product.v1.ConversationService`（绕过本地代理），与 SQLite `instances`/`tasks`/`decisions`/`session_bindings` 交叉对齐输出 5 类会话状态（`running`/`waiting_decision`/`stalled`/`archivable`/`orphan`），提供 ≤2,500 Token 胶囊换班 `handoff` 与默认 `dry_run=true` 的 `archive_done`；宿主 API 缺失或不可达时优雅降级为纯 SQLite 视角（`hostApiAvailable: false`）。
  - `plugins/harnesses/mcp_config.py` 在 `./install.sh`（可用 `--no-mcp` 跳过）无损注册三端 `mcpServers["dev-lead"]`（Antigravity/Cursor/Claude Code），并将 `plugins/dev-lead-panel/agents/devlead_{scout,reviewer}.md` 同步软链至 `~/.claude/agents/`；卸载仅移除 `"dev-lead"` 与 `devlead_*.md`，不触碰既有用户配置。
- **常驻 UDS 控制面、Go 原生 Hook、硬预算上下文与结构化记忆（`core/service.py`、`native/dev-lead-hook/`、`core/context_builder.py`、`core/memory.py`、`core/policy.py`）**：
  - `core/service.py` 监听 `0600` 权限 `<home>/dev-lead.sock`，预热模块与 SQLite 连接池；Go 原生 Hook `native/dev-lead-hook/` 同步直连 UDS 将 `PreToolUse` 压至 P95 ≤ 10 ms，服务未启动时自动回退 Python；同步热路径仅读 SQLite 已启用闸门记录，严禁扫描第三方工作区插件目录。
  - `core/context_builder.py` 硬控恢复上下文 ≤ 2,500 Token，并按需经 `core/memory.py` 召回 ≤ 500 Token 相关长期记忆；`core/policy.py` 按「允许取交集、禁止与人工确认取并集、限额取更严」合并硬权限并与 `leases` 联动拦截资源冲突。
- **私有协调 Hub、三级隐私分域与手机 4 区 PWA（`core/hub.py`、`core/outbox_sync.py`、`core/notifications.py`）**：
  - 私有 Hub 零大模型、全端点 Bearer Token 常量时间鉴权，基于增量 `outbox_events` 幂等同步与跨机 `Lease(epoch)` 抢占；三级隐私分域（`local_only`/`metadata_only`/`shared`）与硬红线脱敏确保源码 diff、transcript、全量日志、本机绝对路径与受保护设备永不出机；合并通知引擎仅提醒待决定/运行异常/待验收三类事件并在自愈后自动撤回。
- **四维正交规则分层（`core/layers.py` + `hooks/layer_sync.py`）**：
  - 按生效范围拆分 **L1 全局（`preferences.md`，可云同步）→ L2 本机（`local.md`，永不云同步）→ L3 仓库（`.dev-lead.md` 共享 + `.dev-lead.local.md` 个人，纯文件系统解析 `.git` / `commondir` 在 worktree 自动回溯主仓并支持子 worktree 局部覆写）→ L4 实例（`instances.rules_md`，自动投影到只读 `state.md` 的 `## 专属角色与规则` 并返回 `hasRules`）**；每层按行安全截断（默认 4000 / 6000 字符，可用 `DEV_LEAD_MAX_LAYER_CHARS` 调整）。
  - Hook 恢复锚点在 `state.md` 已含 `## 专属角色与规则` 时不重复注入 `rules_md`；普通轮次按 4 个独立指纹键增量比对，无变化零输出、改单层只推该层、跨仓切目录自动刷新仓库层；`.gitignore` 与 `standards_repo.py` 拦截 `.dev-lead.local.md` 防止误提交。
- **单一 Python 插件宿主与云端状态同步（`core/plugins/` 15 模块，每文件 ≤ 380 行；`core/sync*.py`）**：
  - **版本契约与宽容解析（`compat.py`、`manifest.py`）**：解耦 `kernelVersion`、`schemaVersion`、`pluginApiVersion`（禁止 `*`/`x` 通配与无上限区间）与 `manifestVersion`；清单解析宽容忽略未知顶层字段与未知 `contributes`，按 `requiredCapabilities` / `optionalCapabilities`（含 `sync.v1` 共 12 项能力）输出 `enabled` / `enabled_degraded` / `incompatible`，并提供 `versions.json` 兼容版本回退查找。
  - **云端状态同步内核与 `sync.v1` 边界（`core/sync.py`、`sync_envelope.py`、`sync_merge.py`、`sync_config.py`、`sync_runner.py`、`cli_sync_handlers.py`）**：
    - 同步元数据（`sync.active_backend`、`sync.host_id`、`sync.last_state`）与 90 天保留期删除墓碑（`sync.tombstones`）存入既有 `meta_kv`；未配置同步时零网络请求、零额外子进程开销；
    - 便携快照信封 `Envelope v1` 导出 `preferences`、`instances`（含 `rules_md`，合并缺少 `rules_md` 键的旧版远端快照时保留本机规则防误擦）、`tasks`、`decisions`、`inbox`、`tombstones`，绝不导出 `local.md` 与 `.dev-lead.local.md`，并彻底剥离本机路径（`workspace`、`owner_cwd`、绝对或含 `..` 的 `summary_path`）、本机监听与会话归属（`monitors_json`、`owner_*`、`session_bindings`）、本地运行态（`agent_id`、`pending_ack`）以及 `plugins`/`plugin_kv`/`plugin_ui_state`/`plugin_cursors`/`events`；内置 `contentSha256` 常量时间校验与 `minReaderEnvelopeVersion` Fail-Closed 前向安全守卫；
    - 合并落盘前自动经 `conn.backup()` 生成 `0600` 滚动热备 `dev-lead.db.bak-pre-sync`，在单个 `BEGIN IMMEDIATE` 事务内执行确定性无损合并（90 天墓碑防复活、活跃 `UNIQUE(ext_ref)` 并发去重并记录冲突、待拍板终态不回滚、`inbox` `consumed_at_ms` 单调保留、`preferences.md` 三方比较分叉时全文备份至 `preferences.conflict-<ts>.md`）、记录 `sync_pulled` 审计事件、推进 `.rev` 并刷新受影响实例只读 `state.md`；
    - `sync configure` 硬拦截敏感键拒绝明文凭据落盘；云同步插件经 `subprocess_stdio`（`MAX_SYNC_STDOUT_BYTES = 4 MiB`）执行 `sync.probe`/`sync.fetch`/`sync.put`，推送遇远端冲突自动 `fetch → 合并 → 重新导出 → 重试 put`（CAS 最多 3 次）；同步状态写入 `overview_card`（`cardId: "cloud-sync"`），切换或停用后端自动清理旧卡片。
  - **三层发现与工作区信任墙（`registry.py`）**：固定按 `plugins/builtin/` → `$DEV_LEAD_HOME/plugins/` → `<workspace>/.dev-lead/plugins/` 发现；内置 `builtin.*` ID 禁止外部覆写；工作区纯 `declarative` 插件可直接生效，工作区可执行插件默认 `untrusted`，须执行 `core/cli.py plugin trust <id>` 锁定目录树 SHA-256 指纹，文件一改立即退回 `untrusted`。
  - **生命周期与零残留治理（`staging.py`、`lifecycle.py`、`doctor.py`、`store.py`、`store_state.py`）**：支持目录与防路径穿越 `.zip` 的 `.staging` 原子安装；升级权限扩大时禁止静默提权并要求显式 `--approve-permissions`，升级前备份目录与 `plugin_kv` JSON，迁移在 `SAVEPOINT` 内执行且失败自动回滚；降级拦截高版本数据覆写；`disable` 清理 `plugin_ui_state` 保留 KV/游标；`uninstall --purge-data` 单事务清空 4 张插件表与私有目录，永不动核心 7 张表；`plugin doctor` 输出全量体检与人话修复提示。
  - **快慢三态 Runner 与声明式原子落盘（`runner.py`、`effects.py`）**：
    - `declarative`（< 2ms 零代码加载）：标准库解释 `gateRules`，输入截断至 8,192 字符防正则回溯；
    - `inproc_python`：按 `(plugin_id, sha256)` 缓存模块至 `dev_lead_ext.*` 命名空间，结合 `inspect.signature` 投影参数子集，仅暴露只读门面 `PluginReadView`（零裸 DB 连接）；
    - `subprocess_stdio`：单次 JSON stdin → stdout，受超时与 1 MiB（`sync.v1` 4 MiB）stdout 上限约束，**环境变量白名单清洗**（仅透传安全基础变量、`DEV_LEAD_HOME` 与已批准 `permissions.env`，始终剥离 `ANTIGRAVITY_SIDECAR_UI_TOKEN`、`AWS_*`、`OPENAI_*` 等未申报密钥）；
    - 声明式 `effects` 在单次 `BEGIN IMMEDIATE` 事务内校验 `permissions_approved.kernel` 后原子提交 `intake`（自带 `UNIQUE(ext_ref)` 活跃防撞单）、`kvPut`、`uiSlots`、`events`、`cursors` 并推进 `.rev`，越权字段丢弃并记入 `plugin_permission_denied` 审计事件。
  - **游标异步事件泵、巡检与只读槽位装配（`pump.py`、`ui_slots.py`）**：
    - `core/store.py` 在 `append_event` 事务外 Fail-Open 启动短命 `core/cli.py plugin pump-events`（`$DEV_LEAD_HOME/.pump.lock` `0600` 非阻塞单工锁防重入，发完即退、无常驻进程），按 `plugin_cursors` 断点续传推送事件；
    - `run_patrols` 按清单 `defaultIntervalSec` 与游标节流执行巡检；`run_plugin_action` 强制校验 `allowedActions` 白名单（越权立即抛 `PermissionError`），其中云同步插件的 `action: "sync_now"` 直调 `sync_runner.sync_now`；
    - `ui_slots.py` 纯只读归组未过期 `plugin_ui_state` 至 4 槽位并精确匹配 `(slot, cardId)` 的 `allowedActions`，同时为处于冷却期的 `tripped` 插件合成轻量顶栏警告胶囊。
- **唯一写入口与领域单一实现（`core/cli.py`、`cli_handlers.py`、`cli_plugin_handlers.py`、`cli_sync_handlers.py`）**：
  - 除基础内核命令（`decisions-snapshot`、`overview-snapshot`、`decision-submit`、`decision-snooze`、`pending-ack-clear`、`instance`、`task`、`decision`、`intake`、`handoff`、`dispatch`、`inbox-drain`、`events`、`gate`）外，提供 `plugin list|sync|enable|disable|trust|doctor|install|upgrade|downgrade|uninstall|pump-events|run-patrols|action`、`sync backends|status|configure|probe|pull|push|now|export|import` 与扩展命令入口 `x <cmd>`（硬锁定 17 个核心命令禁插件覆盖）。
  - 单向只读 `<name>/state.md` 投影（`core/projection.py`）、5 态任务健康引擎（`core/watchdog.py`）、零 Token 路由与名录（`core/router.py` + `core/directory.py`）、纯只读快照（`core/snapshots.py`）继续由内核单一实现。
- **`PreToolUse` 运行时硬闸门 + 插件闸门链（`core/gate.py`）**：
  - 4 条内核硬红线永远最先判且返回 `DENY` 立即短路，任何插件无权改判 `ALLOW`：`owner_mismatch`、`readonly_projection`、`cross_lead_boundary`、`ext_ref_collision`。
  - 内核放行后先在内存跑 `pre_tool_filter`（工具类别 + 预编译正则），未命中直接 0 加载跳过，命中才按「任一 `DENY` 否决」归约。
  - **熔断分级铁律**：`fail_open` 连续失败 3 次自动熔断 10 分钟（指数退避至 60 分钟）；`fail_closed` 高敏安全闸门（如真机护栏）**永不自动熔断绕过**，异常直接 `DENY` 并提示 `python3 core/cli.py plugin disable <id>`。
- **压缩恢复规则 SSOT**：
  - `skills/dev-lead/SKILL.md` 的标记区间与 `hooks/dev-lead-hook.py` 的 `FALLBACK_RECOVERY_RULES` 逐条一致，由 `scripts/check-standards.py --ssot` 强制校验。

#### Layer 2 · 12 个内置插件、私有插件与极薄 Hook（`plugins/builtin/` + `plugins/harnesses/` + `hooks/`）

- **12 个内置插件（`plugins/builtin/`）**：
  - **4 个客户端 Harness 插件**：`harness-antigravity`、`harness-claude`、`harness-codex`、`harness-cursor`，统一用 `dev-lead-plugin.json` 声明别名、识别优先级、徽标、`transportSpec`、`installMeta` 与 `hookConfigSpec`，彻底清零 `core/utils.py`、`install.sh`、`uninstall.sh`、`core/snapshots.py`、`transport.mjs` 与 `client/format.js` 中的 6 处硬编码名单。
  - **3 个云端状态同步插件（`sync.v1` / `subprocess_stdio`）**：`sync-github`（GitHub Contents API Token / 本机 `gh` CLI 自动回退，SHA 409/422 冲突检测，公开仓库风险警告）、`sync-s3`（纯标准库 AWS SigV4 签名，兼容 AWS S3 / R2 / MinIO / OSS / COS / B2，`If-Match`/`If-None-Match` 条件写 412/409 检测）、`sync-webdav`（兼容坚果云 / Nextcloud / 群晖，Bearer/Basic 鉴权、逐级 `MKCOL` 建目录与 ETag `If-Match` 412/423 检测）；三者均默认强制 HTTPS、拒绝 URL 内嵌凭据、限制 4 MiB 响应上限并对报错凭据执行 `[已脱敏]`。
  - **2 个安全闸门插件**：`git-safety-gate`（`declarative`，< 2ms 拦截 `git push --force/-f`、`git reset --hard` 与改写 `.env`）、`protected-device-guard`（`inproc_python` + `fail_closed`，优先经 `PluginReadView.read_local()` 读取 `local.md` 并叠加 `preferences.md` 与配置，对 `adb`/`hdc`/`idevice*`/`fastboot`/`ssh`/`scp` 真机操作硬拦截，放行只读列举）。
  - **3 个业务集成插件（`subprocess_stdio`）**：`github-intake`（经本机 `gh` 拉取指派 Issue 走 `effects.intake` 防撞单 + 巡检滞留 PR + `x github-sync`）、`webhook-notifier`（纯 `urllib.request` 按事件游标推飞书/Slack/通用 Webhook）、`repo-health-patrol`（巡检 > 450 行源码预警、AI 套话回潮、已合入孤儿分支与多余 worktree + `x health-patrol`）。
- **私有插件模板与向后兼容门面**：
  - `plugins/examples/local-daily-brief/` 提供零依赖 `subprocess_stdio` 私有插件示范（`x daily-brief` + `overview_card`），用户把自研插件（含自定义第 4 种 `sync.v1` 后端）装入 `~/.local/share/dev-lead/plugins/` 即可与 `./update.sh` 互不干扰。
  - `plugins/harnesses/` 保留 100% 向后兼容导出门面，并新增 `loader.py`、`spec_reader.py`、`hook_config.py`、`installer.py` 驱动声明式客户端加载与安装卸载。
- **极薄生命周期 Hook（`hooks/dev-lead-hook.py` + `hooks/messages.py`）**：
  - 维持 `< 5s` 极速预算，除 `core/gate.py`（及 `fail_closed` 插件）显式 `DENY` 外全程 Fail-Open；
  - `PreTurn` 仅增加纯 SQL 只读读取未过期 `plugin_ui_state` 告警（`warn`/`danger`/`high`）并按更新时间去重注入，零同步网络 IO。

#### Layer 3 · 极薄 Panel HTTP/SSE 网关（`plugins/dev-lead-panel/sidecars/panel/`）

可通过 Antigravity Sidecar 托管启动，或由 `scripts/dev-lead-panel.sh` 以独立本机服务运行（`127.0.0.1` + 随机 24 字节 Token + `0600` `.panel-url`）。

- **组合根（`server.mjs`）**：装配路由、SSE Hub、`.rev` 监听器与托管更新调度器。
- **HTTP 层（`lib/http/`，7 模块）**：
  - `router.mjs`：声明式路由分发、严格静态白名单托管（含 `styles/*.css` 11 份与 `client/*.js` 17 份）、`/api/file` 内核白名单代理与 `/health`；
  - `api-handlers.mjs`、`plugin-handlers.mjs`、`update-handlers.mjs`：极薄代理处理器；`plugin-handlers.mjs` 提供受 Token/Cookie 鉴权与 64 KiB 请求体上限保护的 `GET /api/plugins` 与 `POST /api/plugins/:id/action`（内核 `allowedActions` 越权拒绝返回 `403`，成功后广播 SSE `state_changed`，支持云同步卡片「立即同步」`sync_now`）；
  - `security.mjs`、`sse.mjs`、`preload.mjs`：常量时间鉴权、顶级导航 `302` 清 `?token=`、`realpathSync` 防逃逸 + `nosniff` + SVG `sandbox` CSP + Range `206` 流式传输、SSE 心跳广播。
- **Infra 层（`lib/infra/`，6 模块）**：
  - `kernel-client.mjs`：唯一跨语言边界，封装 `python3 core/cli.py` JSON RPC（含 `listPlugins` 与 `runPluginAction`）；
  - `rev-watcher.mjs`：仅监听 `.rev`、`preferences.md` 与 `local.md`（80ms 防抖 + 2 秒 `unref()` 兜底轮询），零文件回声；
  - `transport.mjs` + `agentapi.mjs`：改为声明式读取 Harness 清单与快照 `harnesses` 规格构建 `agentapi` 与 `inbox_queued`（含模板化 `detached + unref()` CLI 唤醒）两类通用执行器；
  - `updater-bridge.mjs`：按 `DEV_LEAD_AUTO_UPDATE > local.md > preferences.md > notify` 解析更新策略，桥接根目录 `update.sh --json`（升级后自动幂等 `plugin sync`），独立模式严禁自杀退出。

#### Layer 4 · 模块化面板前端与 4 槽位受控 SDUI（17 份 ESM + 11 份 CSS）

- **样式层（`styles/`，11 份独立 CSS 模块）**：`tokens.css`、`topbar.css`、`popovers.css`、`layout.css`、`quicklook.css`、`decision.css`、`composer.css`、`feedback.css`、`overview.css`、`overview-details.css`、`plugin-slots.css`（100% 复用 `tokens.css` 变量，Paper Light / Obsidian Dark 双主题一致）。
- **逻辑与视图层（`app.js` + `client/` 17 份原生 ESM）**：
  - `client/render-plugin-slots.js` 实现 **4 个受控语义槽位**（`topbar_badge`、`overview_card`、`decision_meta_row`、`drawer_tab`）与 **6 种 v1 原语**（`badge`、`stat_row`、`alert_list`、`key_value`、`markdown_card`、`link`），内建 `sync_now -> 立即同步` 等受控动作文案；
  - 严格安全与兼容边界：严禁第三方插件注入任意 JS/CSS；全量文本经 `escHtml` 转义；`markdown_card` 复用安全渲染器；外链仅放行 `http://` / `https://`；遇到未知未来 `kind`（如 `chart_v2`）安全降级展示 `title + fallbackText` 与版本提示，老快照无 `pluginSlots` 时静默隐藏空槽；
  - `store.js` 同步将快照 `harnesses` 喂给 `format.js` 动态渲染多端徽标，完整保留三栏/双栏/窄侧栏响应式布局、可视化证据预览、一键「直接发」与 5 秒真撤销。

#### Layer 5 · 工程门禁与双页官网编译器（`scripts/` + `.githooks/` + CI）

- **`scripts/check-standards.py`（配合 `standards_git.py`、`standards_repo.py`、`standards_plugins.py`）**：零依赖校验提交格式、分支名、四处版本号同步（含 `core/utils.py` 及插件 `minKernelVersion`）、发布 tag、`SKILL.md`↔Hook SSOT、暂存区卫生、全仓源码 **≤ 1000 行硬上限**（`LEGACY_LINE_LIMITS = {}`，零历史豁免），以及 `--plugin-manifests` 校验全仓 13 份 `dev-lead-plugin.json`（含 `contributes.syncBackends` 规范校验）。
- **`scripts/build-site.py`**：基于 `docs/manual/` 与 `site/src/` 零依赖编译双页静态官网——输出 `site/dist/index.html`、`site/dist/docs.html` 与 `.nojekyll`。

---

## 2. 核心时序：拍板投递、SQLite 事务提交与 `.rev` 实时同步

```mermaid
sequenceDiagram
    participant U as User (Panel UI)
    participant GW as Thin Node Gateway (api-handlers + transport)
    participant KC as Core Kernel CLI (core/cli.py)
    participant DB as dev-lead.db (SQLite WAL v2) & .rev
    participant PUMP as Async Event Pump (plugin_cursors)
    participant HK as Hook (dev-lead-hook.py + harness plugins)
    participant A as Dev Lead Agent

    U->>U: 点击「直接发」或发送决定 (5s 真撤销窗口, 150ms 切下一条)
    Note over U: 若 5s 内关闭页面, pagehide 触发 keepalive 立即刷出
    U->>GW: POST /api/decide (Token 校验 + 5s 去重锁)
    GW->>KC: core/cli.py decision-submit (记 pending_ack / inbox / events)
    KC->>DB: 单事务落盘 + 投影只读 state.md + 推进 .rev
    KC-)PUMP: 事务外 Fail-Open 触发短命 pump-events (.pump.lock 防重入)
    PUMP->>PUMP: 按 plugin_cursors 推给已启用 notifier (如 webhook-notifier)
    GW-->>U: 200 OK + SSE state_changed
    Note over HK,DB: 目标大管家下轮触发 Hook
    HK->>DB: core.drain_inbox() 原子排空 + 只读查未过期 plugin_ui_state 告警
    HK-->>A: 注入 "[dev-lead 面板待执行拍板]" 与去重插件提醒
    A->>KC: core/cli.py decision resolve (执行决定并结单)
    KC->>DB: 事务更新 decisions + 刷新只读 state.md + 推进 .rev
    DB-->>GW: rev-watcher 80ms 防抖推送 SSE state_changed
    U->>GW: GET /api/decisions -> core/cli.py decisions-snapshot (含 harnesses + pluginSlots)
    GW-->>U: 返回最新队列与受控插件槽位 (pending_ack 自动清零)
```

---

## 3. 核心数据流：闸门执行链、云端状态同步与受控 SDUI 槽位

```mermaid
flowchart LR
    subgraph GATE["PreToolUse Gate Chain (core/gate.py + core/plugins/runner.py)"]
        TI["NormalizedEvent (tool_name, tool_input)"] --> CORE4["Kernel 4 Hard Rules (Always First, Unbypassable)"]
        CORE4 -- "ALLOW" --> FILTER["In-Memory pre_tool_filter (0 importlib on miss)"]
        FILTER -- "Hit" --> PG["Plugin Gates (declarative <2ms / inproc_python)"]
        PG -- "fail_closed error" --> DENY["DENY + plugin disable escape hint"]
        PG -- "fail_open 3 errors" --> TRIP["Circuit Breaker (10m..60m) + Topbar Pill"]
    end

    subgraph SYNC["Cloud State Sync (core/sync*.py + sync.v1 plugins)"]
        SCLI["CLI sync now / Panel cloud-sync Button"] --> SRUN["sync_runner.py (CAS retry <= 3)"]
        SRUN -- "sync.probe/fetch/put" --> SPLUG["sync-github / sync-s3 / sync-webdav (4 MiB cap, HTTPS)"]
        SPLUG -- "Envelope v1 (SHA-256)" --> SMERGE["sync_merge.py (Tombstones + ext_ref dedup + 3-way pref)"]
        SMERGE --> SBAK["conn.backup() 0600 -> Single BEGIN IMMEDIATE TX"]
    end

    subgraph SDUI["Controlled 4-Slot SDUI & Async Effects"]
        RUN["subprocess_stdio Plugins (github-intake / repo-health-patrol / local-daily-brief)"] --> EFF["Single-TX effects (intake / kvPut / uiSlots / cursors)"]
        EFF --> UITBL["plugin_ui_state + manifest allowedActions"]
        UITBL --> SNAP["core/plugins/ui_slots.py (Read-Only)"]
        SNAP --> UI["Panel 4 Slots: topbar_badge / overview_card / decision_meta_row / drawer_tab"]
    end
```

---

## 4. 关键架构取舍说明

| 议题 | 设计选择 | 理由 |
|---|---|---|
| **单一 Python 插件宿主** | 插件控制面只建在 `core/plugins/`，Node 面板仅透传 JSON 与受控槽位 | 避免跨语言双宿主重演状态漂移，所有权限检查、配额与熔断在单一内核强制执行。 |
| **云同步内核独占写权 + `sync.v1` 纯传输插件** | 快照导出、SHA-256 验签、确定性合并、墓碑与 `conn.backup()` 热备全在 `core/`，GitHub/S3/WebDAV 插件只负责 `sync.probe/fetch/put`；凭据硬拦截仅走环境变量；零 Schema 升级 | 避免直接拷贝 SQLite 损坏 WAL 或串机污染本机路径，也避免把存储后端写死进内核；未配置同步时零网络开销，后续新增 NAS 或私有对象存储只需写一份 `sync.v1` 插件。 |
| **Schema v5 隔离演进与双向兼容** | 核心 7 表 + 硬内核 5 表 + `memories`/`memories_fts` + 4 张插件表；升级前 `conn.backup()` 热备；`min_reader_schema_version = 1` | 升级不破坏旧数据，兼容时旧内核可安全读写核心表，卸载 `--purge-data` 保证零残留且永不动核心业务账本。 |
| **常驻 UDS + Go 原生 Hook 与零依赖 FTS5** | `dev-lead.sock` 预热连接池 + Go 二进制直连（停服自动回退 Python）；`memories_fts` 配合中文 CJK bigram 切词列 | 消除高频 `PreToolUse` 冷启动延迟至 ≤ 10 ms，且无需外部向量库或分词服务即可在 5 万条记忆下实现毫秒级中英文高召回。 |
| **四维规则正交分层** | `preferences.md`（全局共享）/ `local.md`（本机永不同步）/ `.dev-lead*.md`（仓库共享与个人，worktree 零子进程继承主仓）/ `instances.rules_md`（实例专属，随 `sync.v1` 兼容同步） | 解决本机设备跨机串味、项目规范无法随目录切换与多管家共用单一规则文件的痛点，同时保持 Hook 普通轮次 4 键增量零冗余。 |
| **三层发现与工作区信任墙** | `plugins/builtin/` → `$DEV_LEAD_HOME/plugins/` → `.dev-lead/plugins/`；工作区可执行插件默认 `untrusted` 并锁 SHA-256 | 用户私有定制与 `./update.sh` 洁净工作区检查互不打架，同时防止克隆陌生仓库时静默执行恶意代码。 |
| **热路径零开销与分级熔断** | 内核 4 红线永远先判；`pre_tool_filter` 内存预筛；`fail_open` 3 次熔断、`fail_closed` 永不自动熔断放行 | 普通命令不触发插件加载，高敏安全闸门（如真机护栏）遇异常宁拦勿放，且给出清晰逃生命令。 |
| **4 槽位受控 SDUI 与向前降级** | 6 种受控 v1 原语、全量转义、`http`/`https` 白名单、未知 `kind` 降级渲染 `title + fallbackText` | 彻底封死第三方任意 JS/CSS 注入带来的 XSS 与样式割裂，同时保证老面板遇到新版插件不白屏不报错。 |
| **零历史技术债与清单机检** | `LEGACY_LINE_LIMITS = {}` + 全仓源码 ≤ 1000 行 + `--plugin-manifests` 机检 13 份清单 | 从源头锁住模块体积与插件协议卫生，确保分层模块与插件体系长期可维护。 |
