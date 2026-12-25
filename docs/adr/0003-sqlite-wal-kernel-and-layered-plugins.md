# ADR-0003: Python `sqlite3` WAL 单一内核、硬闸门与插件化契约

## 状态

- **当前状态**：Accepted（已在 v0.5.0 落地）
- **决定日期**：2026-12-25
- **决策依据**：T13-1 第一性原理架构自审自我纠偏结论

## 背景

随多实例、Watchdog、多 Harness、总管派单与决策工作台演进，早期「纯 Markdown 事实源」已在事实上退化为 **12+ 散落状态文件**（`state.md`、`.owner`、`.owner.json`、`registry.json`、`.snooze.json`、`.pending-ack.json`、`inbox.jsonl`、`events.jsonl`、`.sessions/*` 等）与 **3 套跨语言漂移的正则解析器**（`dev-lead-hook.py`、`registry.py`、`parser.mjs`+`watchdog.mjs`）。

由此暴露出四类结构性缺陷：跨语言无锁并发导致的静默丢单与 `.owner` 裂脑、`events.jsonl` 跨语言契约断裂、2,009 行双语言重复更新器且独立模式自杀，以及靠「Prompt 祈祷」维持防撞单与委派纪律而 `PreToolUse` 不可绕过边界闲置 99%。

## 决策

1. **单一事务内核（零外部依赖）**：
   - 使用 Python 3.12 内置 `sqlite3`（WAL 模式 + `busy_timeout` + `0600`）构建单一 `dev-lead.db` 与 `core/` 领域内核；
   - 收敛实例、归属、任务与依赖 DAG、活跃 `UNIQUE(ext_ref)` 原子防撞单、拍板状态机、收件箱、会话绑定与统一毫秒审计表，并提供幂等无损迁移入口 `python3 core/cli.py migrate`。
2. **单向只读投影与人类资产分层**：
   - 每次内核事务提交后自动投影带 `<!-- dev-lead:projection:readonly -->` 标记的只读 `<lead>/state.md`（供人类速览与低 Token 恢复）并推进单文件变更信号 `.rev`；
   - `preferences.md`（手写偏好）与 `reports/*.md`（长文本证据）维持纯 Markdown，不塞入数据库。
3. **激活 `PreToolUse` 硬闸门与 Single Ingress**：
   - 各端 Harness 插件统一保留 `tool_name` / `tool_input`，由 `core/gate.py` 同步拦截旧会话越权写（`owner_mismatch`）、直改 `dev-lead.db` 或只读投影 `state.md`（`readonly_projection`）、跨实例目录越界读写（`cross_lead_boundary`）与活跃 `ext_ref` 撞单（`ext_ref_collision`）；
   - 外部工单/CI 经 `python3 core/cli.py intake` 幂等入库，经 `handoff` 显式移交，彻底解耦持久化队列与非阻塞唤醒。
4. **严格分层与插件化扩展契约**：
   - Node Sidecar 瘦身为极薄 HTTP/SSE 网关（经 `core/cli.py` 读写、仅监听 `.rev` 与 `preferences.md`，删除重复解析器、Watchdog 与 1,400 行重复更新器）；
   - 多 Harness 适配迁入 `plugins/harnesses/`（`HarnessPlugin` 契约 + 注册表），新增客户端通过插件注册接入，主干不堆砌特判。

## 放弃的备选方案与原因

- **继续在 Markdown 上外挂 `claims.py` + 事后正则告警 + Prompt 约定**：无法消除 TOCTOU 竞态与跨语言无锁冲突，属于治标不治本的打补丁。
- **Node 与 Python 双端直连 SQLite**：`node:sqlite` 在 Node 20 不存在且 Node 22 仍为实验特性，双端直写还会重演领域逻辑重复与漂移。
- **引入外部数据库或常驻第三方服务（Postgres / Redis）**：违背单机零外部依赖、秒级安装的设计原则。

## 落地结果与回滚代价

- **真实落地收益（v0.5.0）**：
  - Node 面板后端从 6,017 行（15 文件）减至 2,601 行（13 文件，净删 **3,416 行**）；含前端 JS/CSS 模块化拆分在内，面板整体净删 **3,607 行**；`scripts/` 净减 **916 行**；全仓（不含 `site/dist`）在新增完整 SQLite WAL 内核（`core/` 16 模块）、`plugins/harnesses/`（7 模块）及双页互动官网的前提下仍实现净减 **~2,100 行**；
  - 彻底清空 `scripts/check-standards.py` 中的 `LEGACY_LINE_LIMITS = {}` 历史大文件豁免名单（原 12 份历史超限文件全部清零，覆盖 `core/`、`hooks/`、`plugins/harnesses/`、`scripts/` 与面板前后端共 69 份源码文件全部 ≤ 500 行）。
- **代价与约束**：放弃直接用文本编辑器手改 `state.md` 中的任务/拍板行（改由对话、面板或 `core/cli.py` 操作，`preferences.md` 仍可自由手改）；需维护版本化 Schema 与迁移回归测试。
- **回滚代价**：中高（涉及持久化介质与跨端协议切换）。迁移过程严禁删除或破坏原有 v0.4.0 散落文件，且在独立分支 `refactor/sqlite-kernel` 完成全量单测与真实运行态核验后再合入主干。
