# Changelog

All notable changes to `dev-lead` will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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
