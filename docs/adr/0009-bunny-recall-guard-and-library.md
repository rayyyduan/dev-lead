# ADR-0009: 零模型跨会话召回、回合预算守卫、记忆墓碑与交付物索引（Schema v7）

## 状态

- **当前状态**：Accepted（已落地）
- **决定日期**：2026-12-26
- **前置依赖**：ADR-0003（SQLite WAL 内核）、ADR-0007（热路径常驻控制面与 FTS5 记忆）、ADR-0008（通信中心）

## 背景

日常多实例高频协作下暴露出五类缺口：
- 历史跨会话结论缺少零模型成本的自动预检召回，全靠人工翻找旧窗口；
- 主对话偶尔直接执行全量测试、构建或大范围搜索，缺少纯内存、不拖慢 `PreToolUse` 热路径的回合预算提醒；
- 已拒绝或遗忘的长期记忆容易在后续对话中再次入库，且缺少单条 Token 上限与敏感凭据拦截；
- `reports/` 报告、`evidences` 录屏日志、7 天只读诊断打包与多端已读进度缺少统一索引和乐观并发契约；
- `core/schema.py` 逼近 1000 行上限，且 `./install.sh` 刷新插件后运行中的面板 Sidecar 仍停留旧探针代码。

## 决策

1. **Schema v7 增量建表与 `core/schema_extensions.py` 拆分**：将 v6 通信中心 DDL 与 v7 新表迁入 `core/schema_extensions.py`（原模块重导出保持兼容），`SCHEMA_VERSION` 升至 `7`（维持 `MIN_READER_SCHEMA_VERSION = 1`，升级前自动生成 `0600` 热备 `dev-lead.db.bak-v6`），新增 `memory_tombstones`、`transcript_cursors`、`transcript_messages` + `transcript_messages_fts` 及 `read_states`。
2. **长期记忆守卫（`core/memory_guard.py`）**：写前强制执行 Fail-Closed 校验，包含遗忘墓碑防火墙（按归一化内容哈希与 `source_ref` 阻断复活）、单条 240 Token 硬上限、凭据脱敏拒录与重复/冲突提示；另提供确定性纠偏信号抽样（在 `PreTurn` 最多附 1 行轻量候选提示）和基于 `meta_kv` 的日频整理门禁。
3. **零模型跨会话转录检索与召回预检（`core/transcript_search.py`）**：`hooks/dev-lead-hook.py` 在绑定会话收到新用户输入时，以 ≤15 ms 时间预算增量同步当前 `transcript_path`（跳过工具大输出与 base64），再经实体优先遮罩抽词、稀缺度过滤（≤5/≤2 会话）与防自匹配执行 `precheck_recall()`，命中时 Fail-Open 注入 ≤400 Token `[dev-lead 历史线索]`（截断必标 `(原文 N 字)` 防幻觉），并开放两段式 `search`/`read` MCP 与 CLI 工具。
4. **纯内存回合预算守卫（`core/turn_guard.py`）**：由 `core/service.py` 托管单例 `TurnBudgetTracker`（有界 LRU，开放 `turn_guard_reset` / `turn_guard_status` RPC），在 `core/gate.py` 全部硬闸门放行后以 <0.1 ms、零 DB 写锁执行检查；默认 `soft` 模式只返软提示确保零回归，显式设 `DEV_LEAD_TURN_GUARD=hard` 时达到上限硬拦并引导派发子代理。
5. **交付物索引、只读诊断包、读状态 CAS 与 Sidecar 安全热重载**：`core/library.py` 提供统一交付物索引、带硬时间预算与 `lstat()` 防符号链接逃逸的 7 天只读诊断打包，以及默认 `dry_run=True` 且硬保护活跃租约的清理能力；`core/read_state.py` 实现 `base_revision` 事务内乐观锁与 `MAX(observed_through_ms)` 跨端高水位；`install.sh` 收尾通过 `reload_panel_sidecar()` 按 `lsof -a -p <pid> -d cwd` 精确校验面板目录后向 `Antigravity Helper` / `node server.mjs` 发送 `SIGTERM` 触发热重载（提供 `--no-reload-sidecar` 关闭）。

## 放弃的备选方案与原因

- **内置后台 LLM 记忆改写循环与 Markdown 文件库**：违背零外部依赖与零内置模型调用原则，并破坏 SQLite WAL 单一事实源。
- **把回合预算计数写入 SQLite 表**：会在每次 `PreToolUse` `ALLOW` 路径增加写锁与延迟，威胁 P95 ≤ 10 ms 红线。
- **直接按进程名 `pkill` 面板进程或放任 4 MiB 读状态大对象**：粗暴杀进程存在误杀其他 Node/Electron 进程风险；超大读状态对象会膨胀 WAL，故将 `read_states` 单行收紧至 256 KiB。

## 后果与回滚代价

- **正面收益**：主对话具备零模型费用的跨会话精准回忆与重活防跑飞提醒，长期记忆彻底杜绝删后复活与密钥泄漏，交付物归档与多端已读进度形成统一契约，升级后 Sidecar 自动热重载到位。
- **代价与约束**：`PreTurn` 在绑定会话有新输入时最多增加 ≤15 ms 增量同步开销（严格 Fail-Open）；回合预算默认仅驻留 `dev-lead-service` 内存，重启服务后自然清零。
- **回滚代价**：低。`MIN_READER_SCHEMA_VERSION = 1` 与 `dev-lead.db.bak-v6` 保障无损回退，设置 `DEV_LEAD_TURN_GUARD=off` 或传 `--no-reload-sidecar` 即可即时关闭对应行为。
