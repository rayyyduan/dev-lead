# ADR-0007: 五层工业化控制面、热路径常驻服务、私有协调 Hub 与结构化 FTS5 记忆（Schema v4–v5）

## 状态

- **当前状态**：Accepted（W1–W5 全部落地）
- **决定日期**：2026-12-26
- **前置依赖**：ADR-0003（SQLite WAL 内核）、ADR-0004（微内核插件底座）、ADR-0006（四维规则分层）

## 背景

随着并行任务数、多机协作与跨月运行周期增长，早期纯 CLI 同步冷启动、无证据终态流转、全量快照同步和平面 Markdown 记忆遇到四个瓶颈：高频 `PreToolUse` 每次拉起 Python 延迟偏高；任务完成与拍板投递缺少机器可验证闭环；跨机协作和手机端审批缺少增量事件协调与隐私分域；历史决策与排障经验缺少带来源、可替代、可控 Token 预算的中英文检索能力。

## 决策

1. **硬内核状态机与证据门禁（Schema v4）**：新增 `task_runs`、`evidences`、`leases`、`decision_deliveries`、`outbox_events` 五张核心表，引入 10 态任务生命周期、单调递增 `Lease(epoch)`、确定性直跑存证 `core/cli.py run`、基于工作区指纹的结单证据门禁（`code` 至少 `TEST_VERIFIED`，`ui` 至少 `RUNTIME_VERIFIED`）以及双态决策投递与服务端 5 秒撤回；只读投影 `state.md` 与 `.rev` 统一下移至 `COMMIT` 后执行。
2. **本机常驻 UDS 控制面与 Go 原生 Hook**：新增零依赖 `core/service.py`（`0600` 权限 `<home>/dev-lead.sock`，连接池与模块预热）和零外部依赖 Go 二进制 `native/dev-lead-hook/`，将 `PreToolUse` 热路径压缩至 P95 ≤ 10 ms，服务未启动时自动回退 Python；同步提供 6 段硬预算上下文构建器 `core/context_builder.py`（总计 ≤ 2,500 Token）、四端能力台账 `core/cli.py doctor` 与结构化硬权限引擎 `core/policy.py`（允许取交集、禁止与人工确认取并集）。
3. **私有协调 Hub、三级隐私分域与手机 4 区 PWA**：新增零大模型私有协调服务 `core/hub.py`（Bearer Token 常量时间鉴权、增量 Outbox 幂等推送、`409 LEASE_EXPIRED` 防脑裂、高信噪比三类合并通知并自愈撤回）与 `core/outbox_sync.py`（`local_only`/`metadata_only`/`shared` 分域与硬红线脱敏）；面板新增 `< 720px` 自动切换的手机 4 区极简决策台 PWA，原 `sync.v1` 明确定位为离线备份与迁移工具。
4. **结构化长期记忆与中英文 FTS5（Schema v5）**：幂等升级 `SCHEMA_VERSION = 5`（保持 `MIN_READER_SCHEMA_VERSION = 1`，升级前热备 `dev-lead.db.bak-v4`），新增 `memories` 表（强制非空 `source_ref`，支持 `supersede_memory` 单事务替代与有效期过滤）及 `memories_fts`（`unicode61` 配合 `search_tokens` 的英文标识符拆分 + 中文 CJK bigram 切词）；`search_memories` 与 `context.build` 按需召回硬控 ≤ 500 Token。
5. **插件热路径瘦身**：同步 `PreToolUse` 路径仅查 SQLite 已启用闸门记录，内置 Harness 命中直接走内存缓存，严禁扫描第三方工作区插件市场。

## 放弃的备选方案与原因

- **刻意不做清单**：不在控制面或 Hub 内接入大模型；不建设公有云多租户 SaaS 托管；不在手机端决策台堆叠聊天框或在线写码器；不引入外部向量数据库或 Embedding 运行时依赖；不在同步热路径扫描第三方插件目录。
- **使用 SQLite 默认 `unicode61` 直接搜中文原文**：连续中文会被当作整段单 token 导致漏召回，自建零依赖 CJK bigram + 单字回退列可同时满足 5 万级数据毫秒检索与高召回率。

## 后果与回滚代价

- **正面收益**：形成「硬内核 + 毫秒级热路径 + 隐私分域私有 Hub + 手机决策台 + 结构化 FTS5 记忆」完整五层闭环，10 万任务与 5 万记忆规模下核心查询与检索 P95 远低于 100 ms。
- **代价与约束**：启用原生 Hook 需本机具备 Go 工具链编译一次（无 Go 时自动使用 Python 路径）；记忆写入强制携带 `source_ref` 杜绝无来源幻觉沉淀。
- **回滚代价**：低。`MIN_READER_SCHEMA_VERSION = 1` 保证旧内核仍可安全读取，每次 Schema 迁移前均自动落盘 `0600` 热备 `dev-lead.db.bak-v<old>`；停止 `dev-lead-service` 即自动回退 Python Hook。
