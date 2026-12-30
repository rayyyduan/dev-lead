# Architecture Decision Records (ADR)

本目录记录 `dev-lead` 在**重大架构、存储选型、核心协议与发布模型**上的不可轻易反悔的取舍，防止同类争论反复重演或因遗忘上下文走回老路。

## 索引

| 编号 | 决策主题 | 状态 | 备注 |
|---|---|---|---|
| [ADR-0001](./0001-dual-track-branch-and-standards.md) | `dev` + `main` 轻量双轨制与零依赖本地/CI 双门禁 | Accepted | 2026-12-25 · 已落地 |
| [ADR-0002](./0002-ssot-manual-and-zero-dep-site.md) | `docs/manual/` 单一事实源与零依赖静态官网构建 | Accepted | 2026-12-25 · 已落地 |
| [ADR-0003](./0003-sqlite-wal-kernel-and-layered-plugins.md) | Python `sqlite3` WAL 单一内核、硬闸门与插件化契约 | Accepted | 2026-12-25 · 已在 v0.5.0 落地 |
| [ADR-0004](./0004-microkernel-plugin-architecture.md) | 微内核插件底座、单库隔离存储与双向兼容契约 | Accepted | 2026-12-25 · 已在 v0.6.0 落地 |
| [ADR-0005](./0005-cloud-state-sync.md) | 云端状态同步内核、`sync.v1` 插件协议与确定性合并边界 | Accepted | 2026-12-25 · 已在 v0.7.0 落地 |
| [ADR-0006](./0006-four-layer-rules-and-instance-roles.md) | 四维正交规则分层与实例专属角色规则（Schema v3） | Accepted | 2026-12-25 · 已落地 |
| [ADR-0007](./0007-industrial-control-plane-and-memory.md) | 五层工业化控制面、热路径常驻服务、私有协调 Hub 与结构化 FTS5 记忆（Schema v4–v5） | Accepted | 2026-12-26 · 已落地 |
| [ADR-0008](./0008-message-center-and-runtime-drivers.md) | 通信中心（Message Center）、平等四端 `RuntimeDriver`、Antigravity 反向注册与 `channel.v1`（Schema v6） | Accepted | 2026-12-26 · 已落地 |
| [ADR-0009](./0009-bunny-recall-guard-and-library.md) | 零模型跨会话召回、回合预算守卫、记忆墓碑与交付物索引（Schema v7） | Accepted | 2026-12-26 · 已落地 |
| [ADR-0010](./0010-four-layer-clean-microkernel.md) | 四层清爽微内核物理拆分、减法清单与三道机器门禁 | Accepted | 2026-12-30 · 已落地 |

## 编写触发规则（防流水账）

- **必须新增 ADR**：
  1. 持久化存储介质、核心状态机或跨进程/跨语言数据契约发生改变；
  2. 分层边界、插件扩展点、Hook 拦截语义或安全/鉴权模型调整；
  3. 分支发布模型、更新源契约或构建/部署工具链引入长期约束。
- **不要写 ADR**：日常功能迭代、局部 Bug 修复、UI 样式微调或单文件内部重构。

## 格式与维护约定

- 每份 ADR 保持极简 **30–50 行**，命名 `NNNN-short-kebab-title.md`。
- 固定五节：**状态**（`Proposed` / `Accepted` / `Superseded by ADR-XXXX`）、**背景**、**决策**、**放弃的备选方案与原因**、**后果与回滚代价**。
- 历史结论不原地改写；若后续推翻旧决策，新增编号 ADR 并在旧文档状态栏标注 `Superseded by ADR-XXXX`。
