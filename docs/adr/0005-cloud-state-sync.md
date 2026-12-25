# ADR-0005: 云端状态同步内核、`sync.v1` 插件协议与确定性合并边界

## 状态

- **当前状态**：Accepted（随云端状态同步特性落地）
- **决定日期**：2026-12-25
- **前置依赖**：ADR-0003（SQLite WAL 内核）、ADR-0004（微内核插件底座）

## 背景

`dev-lead` 在本机已经通过 `$DEV_LEAD_HOME/dev-lead.db` 统一管理所有大管家实例、进行中任务、待拍板事项、收件箱和 `preferences.md`。当开发者在公司电脑、家用电脑、云端开发机之间切换时，需要一套零额外基础设施、低心智负担、断网可用且不会把数据越合越乱的多机状态同步方案。

直接同步 SQLite 二进制文件（或丢进网盘自动覆盖）会在多机并发写入时损坏 WAL，也会把本机工作目录、会话 ID、本地 `agent_id` 和临时插件缓存误带到另一台机器。

## 决策

1. **内核独占 SQLite 写权，云存储后端全部走 `sync.v1` 插件协议**：
   - 在 `core/` 落地快照导出（`core/sync.py`）、信封校验（`core/sync_envelope.py`）、确定性合并（`core/sync_merge.py`）和后端调度（`core/plugins/sync_runner.py`、`core/plugins/sync_config.py`）；
   - 云存储后端（内置 GitHub / S3 兼容 / WebDAV，以及任意第三方用户层/工作区层插件）统一通过 `subprocess_stdio` 实现 3 个无状态传输操作：`sync.probe`、`sync.fetch`、`sync.put`，永不接触 `dev-lead.db` 或 `sqlite3.Connection`；
   - 保持 SQLite `SCHEMA_VERSION = 2` 不升版、核心 7 表与插件 4 表零 DDL 变动，同步元数据与墓碑存放在既有 `meta_kv`（`sync.active_backend`、`sync.host_id`、`sync.last_state`、`sync.tombstones`）和 `plugin_ui_state`；未配置云端同步时零网络请求、零额外开销。
2. **便携快照信封 v1（`ENVELOPE_VERSION = 1`）与前向安全守卫**：
   - 导出快照仅携带便携业务字段（`preferences`、`instances`、`tasks`、`decisions`、`inbox`、`tombstones`），彻底剥离本机路径（`workspace`、`owner_cwd`、绝对 `summary_path`）、本机监听与会话归属（`monitors_json`、`owner_*`、`session_bindings`）、本地运行态（`agent_id`、`pending_ack`）以及 `plugins`/`plugin_cursors`/`events`；
   - 信封附带 `minReaderEnvelopeVersion` 与 `contentSha256`：高版本信封要求更高读取版本时 Fail-Closed 拒绝合并并提示升级，哈希校验失配直接拒载，未来新增未知字段宽容忽略。
3. **无损确定性合并、墓碑防复活与并发 CAS 重试**：
   - 删除实例、任务、待拍板时在同事务写入 90 天保留期的 `sync.tombstones`，防止多机合并时已删记录复活；
   - 实例合并保留本机字段；任务按 `updated_at_ms` 合并（同时间戳 `done`/`cancelled` 优先于 `active`），多机并发新增相同 `ext_ref` 的活跃任务时按确定性规则保留胜出者、自动取消重复项并记录冲突，避免触发 SQLite `UNIQUE(ext_ref)` 报错；
   - 待拍板按 `(lead_name, decision_id)` 合并，已 `resolved`/`cancelled` 状态不会被旧 `pending` 回滚；`inbox` 按 `id` 并集且 `consumed_at_ms` 单调保留；`preferences.md` 基于上次同步基线 SHA-256 做三方比较，双端分叉时保留较新版并把被覆盖内容完整备份到 `preferences.conflict-<ts>.md`；
   - 真正落盘前用 `conn.backup()` 生成 `0600` 滚动热备 `dev-lead.db.bak-pre-sync`，随后在单个 `BEGIN IMMEDIATE` 事务内写库、记 `sync_pulled` 审计事件、推进 `.rev` 并刷新受影响实例的只读 `state.md`；
   - 推送遇到远端版本冲突（`conflict: true`）时自动执行 `fetch → 合并 → 重新导出 → 重试 put`（最多 3 次），避免多机并发推状态互相覆盖。
4. **凭证安全与面板一键同步**：
   - `sync configure` 严格拦截 `token`/`secret`/`password`/`access_key`/`secret_key` 等敏感键，拒绝明文落盘并提示对应的环境变量名；子进程执行沿用最小环境变量白名单隔离；
   - 同步状态写入当前后端插件的 `overview_card`（`cardId: "cloud-sync"`），切换或停用后端时清理旧卡片；面板按钮 `action: "sync_now"` 在 `core/plugins/pump.py` 白名单校验后直接触发 `sync_runner.sync_now`。

## 放弃的备选方案与原因

- **直接同步 `dev-lead.db` 二进制文件**：WAL 模式下并发拷贝易产生损坏库，且会串机污染工作目录与会话绑定。
- **把 GitHub/S3/WebDAV 写死在内核 `core/` 里**：违背 ADR-0004 微内核原则，后续新增 NAS、Gitee、自建对象存储都要改内核。
- **把凭证存进 `plugins.config_json`**：明文落盘在 SQLite 与诊断输出中存在泄漏风险，改为环境变量传入并由 `sync configure` 硬拦截更安全。

## 后果与回滚代价

- **正面收益**：多台开发机可按需选择任意 `sync.v1` 插件或离线 `export/import` 同步核心工作账本，冲突零丢字，老版数据库无痛打开。
- **代价与约束**：同步属于按需显式触发（CLI 或面板「立即同步」），不运行后台常驻同步守护进程；本机工作区路径和监听配置需在各自机器按需绑定。
- **回滚代价**：极低。无 Schema 升级，运行 `sync configure --disable` 即可停用同步，每次同步落盘前自动保存 `dev-lead.db.bak-pre-sync` 热备用于秒级还原。
