# Changelog

All notable changes to `dev-lead` will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.7.0] - 2026-12-25

### Added

- **多机云端状态同步内核与 `sync.v1` 插件协议（`core/sync.py`、`core/sync_envelope.py`、`core/sync_merge.py`、`core/plugins/sync_config.py`、`core/plugins/sync_runner.py`、`core/cli_sync_handlers.py`）**：
  - 保持 SQLite `SCHEMA_VERSION = 2` 零 DDL 变动，同步元数据（`sync.active_backend`、`sync.host_id`、`sync.last_state`）与 90 天保留期删除墓碑（`sync.tombstones`）存入既有 `meta_kv`；未配置云同步时零网络请求、零额外子进程开销。
  - 落地便携快照信封 `Envelope v1`（`ENVELOPE_VERSION = 1`）：仅导出 `preferences`、`instances`、`tasks`、`decisions`、`inbox`、`tombstones` 等便携业务字段，彻底剥离本机路径（`workspace`、`owner_cwd`、绝对或含 `..` 的 `summary_path`）、本机监听与会话归属（`monitors_json`、`owner_*`、`session_bindings`）、本地运行态（`agent_id`、`pending_ack`）以及 `plugins`/`plugin_kv`/`plugin_ui_state`/`plugin_cursors`/`events`；内置 `contentSha256` 常量时间完整性校验与 `minReaderEnvelopeVersion` Fail-Closed 前向安全守卫（老内核遇到高版本信封拒绝合并并提示升级，未来新增未知字段宽容忽略）。
  - 实现确定性无损合并引擎：删除实例/任务/待拍板同事务记录 90 天墓碑防止多机复活；实例合并保留本机字段；任务按 `updated_at_ms` 合并（同时间戳 `done` > `cancelled` > `active`），多机并发新增相同 `ext_ref` 活跃任务时按确定性规则保留胜出者、自动将重复项置为 `cancelled` 并记录冲突，避免触发 SQLite `UNIQUE(ext_ref)` 报错；待拍板已 `resolved`/`cancelled` 不回滚为 `pending`；`inbox` 并集合并且单调保留 `consumed_at_ms`；`preferences.md` 基于上次同步基线 SHA-256 做三方比较，双端分叉时保留较新版并将被覆盖内容完整备份至 `0600` 文件 `preferences.conflict-<timestamp_ms>.md`。
  - 真正落盘前自动通过 SQLite `conn.backup()` 生成滚动 `0600` 热备 `dev-lead.db.bak-pre-sync`，随后在单个 `BEGIN IMMEDIATE` 事务内写库、记 `sync_pulled` 审计事件、推进 `.rev` 并刷新受影响实例的只读 `state.md`；推送遇远端版本冲突（`conflict: true`）自动执行 `fetch → 合并 → 重新导出 → 重试 put`（CAS 乐观并发，最多 3 次重试），成功后记录 `sync_pushed` 事件；双向 `sync now` 合并后若内容 SHA-256 与远端一致则自动跳过冗余推送。
  - `sync configure` 严格拦截 `token`/`secret`/`password`/`access_key`/`secret_key`/`api_key`/`private_key`/`authorization`/`bearer`/`cookie` 等敏感配置键，拒绝明文落盘并提示对应环境变量名；接入 `core/cli.py sync backends|status|configure|probe|pull|push|now|export|import` 9 个子命令，并将 `sync` 纳入 18 个核心保留命令清单，新增 `sync.v1` 能力标识与 4 MiB 同步子进程输出上限（`MAX_SYNC_STDOUT_BYTES`）。
- **3 个零依赖内置云同步后端插件（`plugins/builtin/sync-{github,s3,webdav}/`）**：
  - 统一通过 `subprocess_stdio` 实现 `sync.probe`、`sync.fetch`、`sync.put` 三个无状态传输操作，永不直接触碰 `dev-lead.db`；三者均使用纯 Python 3.12 标准库，默认强制 HTTPS、拒绝 URL 内嵌账号密码、重定向二次校验 HTTPS、限制 4 MiB 响应上限，并将错误文本中的凭据自动脱敏为 `[已脱敏]`。
  - `builtin.sync-github`（后端 ID `github`）：支持 GitHub REST Contents API（`DEV_LEAD_SYNC_GITHUB_TOKEN` / `GITHUB_TOKEN` / `GH_TOKEN`）与本机 `gh` CLI 自动回退（`authMode: auto|token|gh`），兼容 GitHub Enterprise（`apiBaseUrl`），按文件 SHA 检测 409/422 并发冲突，自动读取大文件 Blob，并在探测到公开仓库（public）时输出显式风险警告。
  - `builtin.sync-s3`（后端 ID `s3`）：纯标准库实现 AWS Signature Version 4（`AWS4-HMAC-SHA256`）签名，兼容 AWS S3、Cloudflare R2、MinIO、阿里云 OSS、腾讯云 COS 与 Backblaze B2；支持自定义 `endpoint`、`pathStyle`（自定义端点默认开启，可显式设 `false` 切 Virtual-Hosted）与 STS 临时会话令牌，使用 `If-Match` / `If-None-Match: *` 条件写检测 412/409 并发冲突并在服务端返回 501 时给出清晰说明。
  - `builtin.sync-webdav`（后端 ID `webdav`）：兼容坚果云、Nextcloud、群晖等标准 RFC 4918 WebDAV 服务，支持 Bearer Token（优先）与 Basic 鉴权、`HEAD` / `PROPFIND Depth: 0` 双探测、首次推送逐级 `MKCOL` 自动建目录，以及基于 ETag `If-Match` 的 412/423 冲突检测（无 ETag 返回时自动 `HEAD` 补查）。
- **离线快照导入导出与面板 `cloud-sync` 一键同步卡片**：
  - 新增 `core/cli.py sync export --out <file>`（`0600` 权限写出便携快照 JSON）与 `core/cli.py sync import --in <file> [--dry-run]`（校验并确定性合并离线快照），断网或跨隔离环境同样可迁移同步状态。
  - 面板在途总览自动渲染当前已配置同步后端的 `cloud-sync` 总览卡片（`overview_card` 槽位、`key_value` 原语，展示同步后端、上次同步、状态概览与同步状态），切换或停用后端自动清理旧卡片；点击卡片「立即同步」按钮（`allowedActions: ["sync_now"]`）经 `core/plugins/pump.py` 白名单校验直调 `sync_runner.sync_now`，用户自研第三方 `sync.v1` 插件同样原生享受该闭环。

### Changed

- **插件规范校验扩展与全仓指标同步**：`scripts/standards_plugins.py` 新增 `contributes.syncBackends` 清单校验，全仓 `--file-size` 覆盖增至 112 份源码文件（全部 ≤ 500 行，`LEGACY_LINE_LIMITS = {}`），`--plugin-manifests` 机检全仓 13 份 `dev-lead-plugin.json`。
- **同步 `v0.7.0` 版本与文档官网**：新增 `ADR-0005`（`docs/adr/0005-cloud-state-sync.md`），升级 3 处 SSOT 版本号至 `0.7.0`（`plugin.json`、`package.json`、`server.mjs`），更新架构文档、README、面板文档、6 章产品说明书与双页官网。

## [0.6.0] - 2026-12-25

### Added

- **微内核插件底座与 Schema v2 双向兼容（`core/plugins/`、`core/schema.py`）**：
  - `SCHEMA_VERSION` 升级至 `2`、`MIN_READER_SCHEMA_VERSION = 1`，既有 7 张核心表保持零结构改动，按顺序幂等迁移新增 4 张隔离插件表（`plugins`、`plugin_kv`、`plugin_ui_state`、`plugin_cursors`）；旧库升级前经 SQLite `conn.backup()` 自动生成 `0600` 热备 `dev-lead.db.bak-v<old>`，并按 `min_reader_schema_version` 实现双向兼容防护（兼容时允许旧内核安全读写核心表，不兼容时 Fail-Closed 拒绝写入并给出回滚路径）。
  - 新增 `core/plugins/`（13 个纯 Python 3.12 标准库模块，每文件 ≤ 360 行），落地 4 轨版本解耦（`kernelVersion`/`schemaVersion`/`pluginApiVersion` 禁用 `*` 通配/`manifestVersion`）、宽容清单解析与 `required/optional` 能力降级（`enabled_degraded`）、`versions.json` 兼容回退、三层发现（`plugins/builtin/` → `$DEV_LEAD_HOME/plugins/` → `<workspace>/.dev-lead/plugins/`，保护 `builtin.*` 禁止外部覆写，工作区可执行插件默认 `untrusted` 须 `plugin trust` 锁 SHA-256 指纹且改动自动失效）、`plugin_kv` 64 KiB / 4 MiB 配额与备份、`.staging` 原子安装、升级权限扩大阻断与 `SAVEPOINT` 迁移回滚、降级数据防护、`uninstall --purge-data` 零残留清理与 `plugin doctor` 健康体检。
  - `core/cli.py` 与 `core/cli_plugin_handlers.py` 接入 `plugin list|sync|enable|disable|trust|doctor|install|upgrade|downgrade|uninstall|pump-events|run-patrols|action` 与扩展命令入口 `core/cli.py x <cmd>`（硬锁定 17 个内核保留命令禁止覆盖）。
- **快慢三态 Runner、`PreToolUse` 插件安全闸门与 5 个内置插件 + 1 个私有插件模板**：
  - `core/plugins/runner.py` 与 `core/plugins/effects.py` 实现 `declarative`（< 2ms 零代码规则引擎）、`inproc_python`（按 `(id, sha256)` 缓存 + 签名子集投影 + 只读门面 `PluginReadView` 零裸连接）、`subprocess_stdio`（单次 JSON stdin/stdout + 超时/1 MiB 输出上限 + 环境变量白名单清洗剥离 `ANTIGRAVITY_SIDECAR_UI_TOKEN` 与未申报密钥）三态执行，以及单事务声明式 `effects`（`intake`/`kvPut`/`uiSlots`/`events`/`cursors`）原子落盘与越权审计。
  - `core/gate.py` 维持 4 条内核硬红线永远最先执行且任何插件无法改判 `ALLOW`；内核放行后先在内存跑 `pre_tool_filter` 零加载过滤再调度已启用闸门插件。严格执行分级熔断：`fail_open` 插件连续失败 3 次自动熔断 10 分钟（指数退避上限 60 分钟）；`fail_closed` 高敏安全闸门永不自动熔断绕过，异常直接拦截并输出 `plugin disable` 逃生命令。
  - 新增 5 个内置功能插件：`builtin.git-safety-gate`（声明式拦截 `git push --force/-f`、`git reset --hard` 与改写 `.env`，放行 `.env.example/.sample/.template`）、`builtin.protected-device-guard`（`inproc_python` + `fail_closed`，读取 `preferences.md` 与配置硬拦截未经同意的 `adb`/`hdc`/`idevice*`/`fastboot`/`ssh`/`scp` 真机操作，放行只读列举）、`builtin.github-intake`（经本机 `gh` 拉取指派 Issue 走 `effects.intake` 事务防撞单入库、巡检滞留 PR、`x github-sync`）、`builtin.webhook-notifier`（纯 `urllib.request` 按事件游标异步推送飞书/Slack/通用 Webhook）与 `builtin.repo-health-patrol`（巡检 > 450 行源码预警、AI 套话回潮与孤儿分支/worktree，`x health-patrol`）。
  - 新增私有插件示范模板 `plugins/examples/local-daily-brief/`（`local.daily-brief`，提供 `core/cli.py x daily-brief` 并写入总览日报卡片）。
- **游标异步事件泵、`PreTurn` 只读提醒与面板 4 槽位受控 SDUI 渲染器**：
  - `core/plugins/pump.py` 基于 `$DEV_LEAD_HOME/.pump.lock`（`0600` 非阻塞单工锁）与 `plugin_cursors` 实现断点续传异步事件泵（`append_event` 事务外 Fail-Open 触发短命子进程，发完即退、无常驻进程）与节流巡检调度；`hooks/dev-lead-hook.py` 仅做纯 SQL 只读查询未过期 `plugin_ui_state` 告警并按更新时间去重注入。
  - `core/plugins/ui_slots.py` 在 `/api/decisions` 与 `/api/overview` 快照中纯只读装配 `pluginSlots`（`topbarBadges`、`overviewCards`、`decisionMetaByKey`、`drawerTabs`），按 `(slot, cardId)` 精确挂载清单 `allowedActions`，并为 `tripped` 熔断插件合成轻量顶栏提醒胶囊。
  - 面板新增 `lib/http/plugin-handlers.mjs`（受 Token/Cookie 鉴权保护的 `GET /api/plugins` 与 `POST /api/plugins/:id/action`，64 KiB 请求体上限 + 内核 `allowedActions` 白名单拒绝返回 `403`）、`client/render-plugin-slots.js` 与 `styles/plugin-slots.css`（100% 复用 `tokens.css` 深浅双主题），受控渲染 6 种 v1 原语（`badge`/`stat_row`/`alert_list`/`key_value`/`markdown_card`/`link`，外链仅放行 `http`/`https`，严禁任意 JS/CSS 注入）；遇到未知未来 `kind`（如 `chart_v2`）安全转义降级渲染 `title + fallbackText` 与版本提示。

### Changed

- **4 端 Harness 收编为内置标准插件并清零 6 处客户端硬编码**：新增 `plugins/builtin/harness-{antigravity,claude,codex,cursor}/`（保留 `plugins/harnesses/` 100% 向后兼容导出门面，新增 `loader.py`、`spec_reader.py`、`hook_config.py`、`installer.py`），清零 `core/utils.py`、`install.sh`、`uninstall.sh`、`core/snapshots.py`、`lib/infra/transport.mjs` 与 `client/format.js` 中的 6 处客户端硬编码名单；`update.sh` 在快进更新与本地同步后自动幂等运行 `core/cli.py plugin sync`（Fail-Open 不阻断升级）；接入第 5 客户端只需放一份清单插件即可全链路自动生效。
- **规范校验器覆盖插件清单与 100 份源码**：`scripts/check-standards.py` 联动新增 `scripts/standards_plugins.py`，将 `core/plugins/`、`plugins/builtin/`、`plugins/examples/` 纳入 `--file-size`（100 份源码全部 ≤ 500 行，`LEGACY_LINE_LIMITS = {}`），新增 `--plugin-manifests` 机检全仓 10 份 `dev-lead-plugin.json`。
- **同步 `v0.6.0` 版本与文档官网**：新增 ADR-0004，同步三处版本号至 `0.6.0`（`plugin.json`、`package.json`、`server.mjs`），更新架构文档、6 章产品说明书、面板文档与双页官网。

## [0.5.0] - 2026-12-25

### Added

- **SQLite WAL 单一内核与自动无损迁移（`core/`）**：使用 Python 3.12 标准库 `sqlite3`（WAL 模式 + `busy_timeout` + `0600` 权限）收敛实例、归属锁、任务与依赖链、待拍板、收件箱、会话绑定与毫秒级审计事件至单一 `dev-lead.db`；首次启动自动幂等无损迁移 v0.4.0 散落状态文件（`state.md`、`.owner`、`.owner.json`、`.snooze.json`、`.pending-ack.json`、`inbox.jsonl`、`events.jsonl`、`.sessions/*`）且保留原始文件不删；提供 `python3 core/cli.py` 作为唯一内核读写 CLI（含 `migrate`、`instance`、`task`、`decision`、`intake`、`handoff`、`dispatch`、`inbox-drain`、`events`、`gate`、`decisions-snapshot`、`overview-snapshot`）。
- **单向只读 `state.md` 投影与活跃 `UNIQUE(ext_ref)` 事务防撞单**：内核每次写事务提交后自动原子生成带 `<!-- dev-lead:projection:readonly -->` 标记的只读 `<name>/state.md` 并推进单文件变更信号 `.rev`；数据库部分唯一索引 `UNIQUE(ext_ref) WHERE status = 'active'` 在事务层防止不同大管家重复接手同一外部单号，配合 `intake` 幂等入库与 `handoff` 显式移交彻底消除撞单；`preferences.md` 与 `reports/*.md` 继续保留纯 Markdown。
- **`PreToolUse` 四类运行时硬闸门（`core/gate.py`）**：工具执行前同步拦截旧会话失权写入（`owner_mismatch`）、直接修改 `dev-lead.db` 或只读投影 `state.md`（`readonly_projection`）、跨大管家目录越界读写（`cross_lead_boundary`，总管仅允许只读其他大管家的 `reports/*.summary.md`）、以及重复派发已被他人活跃持有的外部单号（`ext_ref_collision`，直接返回可执行的 `handoff` 命令）。
- **可插拔 Harness 插件层（`plugins/harnesses/`）**：按 `HarnessPlugin` 抽象契约和插件注册表拆分为 `antigravity.py`、`claude.py`、`codex.py`、`cursor.py` 与 `registry.py`，统一向 `PreToolUse` 传递 `tool_name` / `tool_input`，新增客户端直接注册接入。
- **双页静态产品官网与独立说明书阅读器**：重构 `scripts/build-site.py`（从 1,428 行精简至 445 行），基于 `site/src/` 与 `docs/manual/` 零依赖编译输出独立产品介绍与互动演练页（`site/dist/index.html`）、6 章全文检索说明书阅读器（`site/dist/docs.html`）与 `.nojekyll`。

### Changed

- **极薄 Node Sidecar 网关与前端/样式全模块化**：Node 面板服务端瘦身为纯 HTTP/SSE 网关——通过 `kernel-client.mjs` 调用 `core/cli.py` 读写、通过 `rev-watcher.mjs` 仅监听 `.rev` 与 `preferences.md` 消除文件回声风暴、通过 `transport.mjs` 写入 SQLite `inbox` 并以非阻塞子进程按需唤醒 Claude/Codex CLI、通过 `updater-bridge.mjs` 复用 `update.sh --json` 且严格禁止独立模式自杀退出；面板整体净删 **~3,600 行**（Node 后端从 6,017 行减至 2,601 行，净删 3,416 行）。原 2,835 行单文件 `styles.css` 拆为 `styles/` 下 10 份模块样式表，`app.js` 与 `renderer.js` 拆为 `client/` 下 16 份原生浏览器 ESM 模块。
- **全仓零历史超限豁免**：清空 `scripts/check-standards.py` 中的 `LEGACY_LINE_LIMITS = {}`（原 12 份历史超限文件全部清零），拆分校验器自身为 `check-standards.py` + `standards_git.py` + `standards_repo.py`，并将 `--file-size` 扫描范围扩展至 `core/`、`hooks/`、`plugins/harnesses/`、`scripts/` 与面板前后端全部 69 份源码文件，单文件严格 ≤ 500 行。
- **三处版本号同步升级至 `0.5.0`**（`plugin.json`、`package.json`、`server.mjs`），同步更新架构文档、产品说明书、ADR-0003 与官网文案。

### Removed

- 移除 Node 端重复领域与基础设施模块（`parser.mjs`、`lib/domain/{parser,watchdog,decisions-service}.mjs`、`lib/infra/{fs-store,watcher,audit-log,harness-transport,updater}.mjs`）、旧单文件 `styles.css`、旧 `hooks/harness_adapters.py` 与 `hooks/registry.py`（职责完整收敛至 `core/` 与 `plugins/harnesses/`）。

## [0.4.0] - 2026-12-25

### Added

- **Multi-Harness Support**: Added zero-dependency lifecycle & transcript adapters (`hooks/harness_adapters.py`), cross-harness decision transport (`plugins/dev-lead-panel/sidecars/panel/lib/infra/harness-transport.mjs`), `install.sh --harness <list>` / `uninstall.sh` / `update.sh` multi-client orchestration, and standalone panel launcher (`scripts/dev-lead-panel.sh`) for Antigravity, Claude Code, Cursor, and Codex.
- **Decision Workbench & In-Flight Overview UI**: Upgraded the Sidecar Web UI to a Linear-inspired 2/3-pane workbench (`>=900px` Queue Rail + `>=1180px` Quick Look split) with narrow-pane safe popovers, one-click recommended option dispatch with 5-second true undo & `.pending-ack.json` tracking, standalone browser theme switcher, WCAG AA contrast across light/dark themes, and an on-demand In-Flight Overview tab.
- **Watchdog Reconciliation & Immutable Audit Log**: Added `lib/domain/watchdog.mjs` (`ready_to_collect`, `blocked`, `next_ready`, `stalled`, `active` states with `after:T#` dependency unblocking), `0600` append-only `events.jsonl` audit log (`lib/infra/audit-log.mjs`), and hook recovery reconciliation alerts.
- **Progressive Dev-Lead Registry & Meta-Lead Mode**: Added `hooks/registry.py` with L1 deterministic natural-language routing recommendations, L2 one-line sibling directory roster to prevent cross-instance interference, and Meta-Lead (总管) orchestration support.
- **Zero-Dependency Auto-Updater**: Added `update.sh` (`--check`, `--json`, `--force-sync`), `0600` `.install-meta.json` tracking, and in-panel update notifications with one-click hot sync.
- **Automatic Session Name-Badge**: Added automatic per-session instance title formatting (`🐱 <name>` / custom prefix / `[dev-lead] <name>`) with strict single-session deduplication in `hooks/dev-lead-hook.py`.
- **Engineering Standards & Dual-Track Workflow**: Added `dev` + `main` lightweight dual-track workflow, `CONTRIBUTING.md`, `.dev-lead.md`, `.editorconfig`, `.gitattributes`, `scripts/check-standards.py` (`--commit-msg`, `--commit-range`, `--branch`, `--tag`, `--staged`, `--versions`, `--ssot`, `--all`), `.githooks/{pre-commit,commit-msg,pre-push}`, PR template, and GitHub Actions CI enforcement.

### Changed

- Refactored Sidecar backend into layered `lib/{domain,infra,http}` modules and frontend into native ESM `client/` modules with comprehensive Python & Node test suites.
- Updated `README.md` and `docs/architecture.md` to reflect the v0.4.0 multi-harness architecture, directory layout, and engineering discipline.

## [0.2.0] - 2026-12-24

### Added

- **Decision Letter + Triage Queue Sidecar Panel** (`d813aad`): Introduced zero-dependency Sidecar Web UI with single-card focus triage, unified reply composer, 5-second optimistic undo, read-only Quick Look evidence preview with symlink escape protection & HTTP Range streaming, SSE live sync, and HttpOnly Cookie auth.

### Changed

- Refined narrow-pane layout, favicon, sub-bullet option parsing, and `--link-plugin` symlink installation (`1a31159`).

## [0.1.0] - 2026-12-24

### Added

- Initial `dev-lead` repository (`a52f105`) with `/dev-lead` multi-instance skill, compaction-resilient Antigravity `PreInvocation`/`PreToolUse` hook with ownership locking, Sidecar panel POC, `install.sh` / `uninstall.sh`, and baseline test suites.
