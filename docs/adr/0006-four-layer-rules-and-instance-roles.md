# ADR-0006: 四维正交规则分层与实例专属角色规则（Schema v3）

## 状态

- **当前状态**：Accepted（随四维规则与角色分层特性落地）
- **决定日期**：2026-12-25
- **前置依赖**：ADR-0003（SQLite WAL 内核）、ADR-0005（云端状态同步）

## 背景

在多机同步与多仓库并行使用下，原先把所有偏好、设备名单、项目规范和单管家要求都堆进全局 `preferences.md` 会引发三类冲突：跨机同步时本机设备 UDID 与路径会串到另一台电脑；切换仓库时项目约定无法跟随工作目录自动加载；同一仓库下开多个分工不同的大管家时，各自专属角色和审查准则缺少独立落盘位置。

## 决策

1. **建立四维正交规则层（后层覆盖前层，按行安全截断）**：
   - **L1 全局共享（`$DEV_LEAD_HOME/preferences.md`）**：跨机器、跨项目的通用沟通习惯与红线，参与 `sync.v1` 云同步；
   - **L2 本机私有（`$DEV_LEAD_HOME/local.md`）**：本机受保护设备、本地路径、本机回复风格与自动更新覆写，永不进入云同步快照；`PreToolUse` Gate 3 显式放行读写，`protected-device-guard` 优先读取并叠加 `preferences.md`，面板 `rev-watcher.mjs` 与 `updater-bridge.mjs` 同步监听与生效（优先级 `ENV > local.md > preferences.md`）；
   - **L3 仓库规则（`.dev-lead.md` + `.dev-lead.local.md`）**：纯文件系统解析 `.git` 与 `commondir`（零 `git` 子进程），在 git worktree 下自动回溯继承主仓 `.dev-lead.local.md` 并允许子 worktree 局部覆写；`.gitignore` 与 `check-standards.py --staged` 拦截 `.dev-lead.local.md` 防止误提交；
   - **L4 实例专属规则（SQLite `instances.rules_md`）**：随实例持久化与云同步，通过 `core/cli.py instance upsert --rules / --rules-file` 维护，自动投影至只读 `<lead>/state.md` 的 `## 专属角色与规则` 区块。
2. **SQLite Schema v3 幂等升级与 `sync.v1` 双向兼容**：
   - `SCHEMA_VERSION` 升至 `3`，保持 `MIN_READER_SCHEMA_VERSION = 1`；升级前经 `conn.backup()` 自动保存 `0600` 热备 `dev-lead.db.bak-v2`，通过 `PRAGMA table_info(instances)` 幂等执行 `ALTER TABLE instances ADD COLUMN rules_md TEXT NOT NULL DEFAULT ''`；
   - `sync.v1` 快照同步 `rules_md`；合并收到缺少 `rules_md` 键的旧版远端快照时保留本机规则防误擦，`local.md` 与 `.dev-lead.local.md` 绝不写入快照。
3. **Hook 恢复去重与四键增量同步（`hooks/layer_sync.py`）**：
   - 恢复锚点在 `state.md` 已包含 `## 专属角色与规则` 时不重复贴出 `rules_md`；普通轮次独立比对 `last_prefs_hash`、`last_local_hash`、`last_repo_rules_hash`、`last_instance_rules_hash`，无变化零注入，改哪一层只推哪一层。

## 放弃的备选方案与原因

- **继续全部堆进 `preferences.md`**：无法隔离本机敏感设备与项目规范，多机云同步会反复互相污染。
- **在 Hook 中调用 `git rev-parse` 查找主仓**：每轮 Hook 多一次子进程开销，纯文件系统读取 `.git` 与 `commondir` 零开销且跨平台稳定。
- **单实例规则改存独立散落文件 `<lead>/rules.md`**：脱离 SQLite 事务与 `sync.v1` 合并链路，容易与只读投影 `state.md` 产生双份漂移。

## 后果与回滚代价

- **正面收益**：全局、本机、仓库、实例四类规则各归其位，worktree 开箱继承个人项目习惯，Hook 普通轮次保持零冗余 Token。
- **代价与约束**：每层注入按默认字符预算按行截断（可用 `DEV_LEAD_MAX_LAYER_CHARS` 调整），避免超长规则挤爆上下文。
- **回滚代价**：极低。`MIN_READER_SCHEMA_VERSION = 1` 保证旧内核仍可安全读写，且升级前已自动落盘 `dev-lead.db.bak-v2` 热备。
