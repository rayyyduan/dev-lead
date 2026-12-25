# ADR-0003: Python `sqlite3` WAL 单一内核、硬闸门与插件化契约

## 状态

- **当前状态**：Proposed（计划于特性分支 `refactor/sqlite-kernel` 分三阶段实施）
- **决定日期**：2026-12-25
- **决策依据**：T13-1 第一性原理架构自审自我纠偏结论

## 背景

随多实例、Watchdog、多 Harness、总管派单与决策工作台演进，早期「纯 Markdown 事实源」已在事实上退化为 **12+ 散落状态文件**（`state.md`、`.owner`、`.owner.json`、`registry.json`、`.snooze.json`、`.pending-ack.json`、`inbox.jsonl`、`events.jsonl`、`.sessions/*` 等）与 **3 套跨语言漂移的正则解析器**（`dev-lead-hook.py`、`registry.py`、`parser.mjs`+`watchdog.mjs`）。

由此暴露出四类结构性缺陷：跨语言无锁并发导致的静默丢单与 `.owner` 裂脑、`events.jsonl` 跨语言契约断裂、2,009 行双语言重复更新器且独立模式自杀，以及靠「Prompt 祈祷」维持防撞单与委派纪律而 `PreToolUse` 不可绕过边界闲置 99%。

## 决策

1. **单一事务内核（零外部依赖）**：
   - 使用 Python 3.12 内置 `sqlite3`（WAL 模式 + `busy_timeout` + `0600`）构建单一 `dev-lead.db` 与 `core/` 领域内核；
   - 收敛实例、归属、任务与依赖 DAG、活跃 `UNIQUE(ext_ref)` 原子防撞单、资源租约、拍板状态机、收件箱与统一毫秒审计表，并提供幂等无损迁移工具 `dev-lead migrate`。
2. **单向只读投影与人类资产分层**：
   - 每次内核事务提交后自动投影只读 `<lead>/state.md`（供人类速览与低 Token 恢复）并推进单文件变更信号 `.rev`；
   - `preferences.md`（手写偏好）与 `reports/*.md`（长文本证据）维持纯 Markdown，不塞入数据库。
3. **激活 `PreToolUse` 硬闸门与 Single Ingress**：
   - 各端 Harness 适配器统一保留 `tool_name` / `tool_input`，由 `PreToolUse` 同步拦截重复派单、跨实例越界读改、手改投影 `state.md` 与租约冲突；
   - 外部工单/CI 经 `dev-lead intake` 幂等入库，彻底解耦持久化队列与非阻塞唤醒。
4. **严格分层与插件化扩展契约**：
   - Node Sidecar 瘦身为极薄 HTTP/SSE 网关（经内核 RPC 读写、仅监听 `.rev` 与 `reports/`，删除重复解析器、Watchdog 与 1,400 行重复更新器）；
   - 多 Harness 适配、外部工单源与投递通道统一通过明确契约插件化注册，杜绝主干堆砌特判。

## 放弃的备选方案与原因

- **继续在 Markdown 上外挂 `claims.py` + 事后正则告警 + Prompt 约定**：无法消除 TOCTOU 竞态与跨语言无锁冲突，属治标不治本的打补丁。
- **Node 与 Python 双端直连 SQLite**：`node:sqlite` 在 Node 20 不存在且 Node 22 仍为实验特性，双端直写还会重演领域逻辑重复与漂移。
- **引入外部数据库或常驻第三方服务（Postgres / Redis）**：违背单机零外部依赖与秒级安装的产品根基。

## 后果与回滚代价

- **正面后果**：预计净删 3,300–4,500 行重复与补丁代码；以 ACID 约束和 `PreToolUse` 硬边界物理根治撞单、丢单与多端漂移。
- **负面后果**：放弃直接用文本编辑器手改 `state.md` 中的任务/拍板行（改由对话、面板或内核 CLI 操作，`preferences.md` 仍可自由手改）；需维护版本化 Schema 与迁移测试。
- **回滚代价**：中高（涉及持久化介质与跨端协议切换）。强制在独立分支 `refactor/sqlite-kernel` 分阶段交付，迁移前保留只读备份，未完成全量端到端实测前绝不合入 `main`。
