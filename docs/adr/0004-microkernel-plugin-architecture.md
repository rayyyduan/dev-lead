# ADR-0004: 微内核插件底座、单库隔离存储与双向兼容契约

## 状态

- **当前状态**：Accepted（已在 v0.6.0 全量落地）
- **决定日期**：2026-12-25
- **决策依据**：T16 双模型架构盲评融合方案（Carbon + Neon）

## 背景

`v0.5.0` 将状态统一到 `core/` 与 SQLite WAL，但新增客户端适配、业务安全闸门、外部工单同步、异步通知、巡检提醒与面板扩展卡片仍缺少统一插件底座：直接在仓库改代码会破坏 `./update.sh` 洁净工作区检查，随意加表或改协议则会造成升级断生态、降级毁数据、卸载留垃圾。

## 决策

1. **单一 Python 插件宿主与微内核硬边界**：
   - 插件控制面只建在 `core/plugins/`（零外部依赖、全文件 ≤ 500 行），Node 面板仅透传声明式 JSON 槽位；
   - 核心 7 张表、SQLite 写事务、`.rev`、`state.md` 只读投影、4 条核心硬闸门、活跃 `UNIQUE(ext_ref)` 与 5 态 Watchdog 永久留在内核，任何插件无权绕过。
2. **Schema v2 隔离四表与双向保护**：
   - 保持既有 7 张核心表零结构改动，在 `core/schema.py` 按顺序幂等迁移新增 `plugins`、`plugin_kv`、`plugin_ui_state`、`plugin_cursors`；
   - 迁移旧库前通过 `conn.backup()` 自动生成 `0600` 热备 `dev-lead.db.bak-v<old>`；通过 `meta_kv['min_reader_schema_version']` 控制跨版本兼容——兼容时允许旧内核安全读写核心表，不兼容时 Fail-Closed 拒绝写入并给出回滚路径。
3. **三层发现、信任墙与容错分级**：
   - 发现顺序固定为 `plugins/builtin/`、`$DEV_LEAD_HOME/plugins/`、`<workspace>/.dev-lead/plugins/`；内置 ID 禁止外部覆写；工作区可执行插件默认 `untrusted`，须显式 `plugin trust` 锁 SHA-256 指纹，文件改动即自动退回 `untrusted`（纯 `declarative` 规则可直接生效）；
   - `fail_open` 插件连续失败 3 次自动熔断 10 分钟并指数退避至 60 分钟；`fail_closed` 高敏安全闸门永不自动熔断绕过，异常直接拦截并输出明确 `plugin disable` 逃生命令。
4. **4 轨版本解耦与确定性生命周期**：
   - 解耦 `kernelVersion`、`schemaVersion`、`pluginApiVersion`（禁止 `*` 通配）、`manifestVersion`，清单解析宽容忽略未知字段与未知 `contributes`，支持 `required/optional` 能力降级与 `versions.json` 兼容回退；
   - 升级时权限扩大必须重新授权（禁止静默提权），迁移在 `SAVEPOINT` 内执行并带目录与 KV 备份自动回滚；降级拦截高版本数据覆写；`disable` 仅清 UI 卡片，`uninstall --purge-data` 单事务清空 4 张插件表与私有目录，永不动核心业务账本。

## 放弃的备选方案与原因

- **在 Node Sidecar 再建第二套后端插件宿主**：会重演 ADR-0003 刚消灭的跨语言状态双写与逻辑漂移。
- **允许插件直接 `ALTER TABLE` 或给核心表加通用扩展列**：增加旧内核降级风险，卸载难以保证零残留。
- **允许第三方插件向面板注入任意 JS/CSS**：破坏零构建、深浅主题一致性与严格 CSP，且带来 XSS 风险。

## 后果与回滚代价

- **正面收益**：新增业务能力收敛为独立插件目录，用户私有定制与 `./update.sh` 互不干扰，内核升降级与插件卸载具备机器可验证的安全边界。
- **代价与约束**：插件须遵守 `dev-lead-plugin.json` 声明契约与 64 KiB/4 MiB KV 配额，并在 `scripts/check-standards.py` 接受行数与清单机检。
- **回滚代价**：低。Schema v2 只新增 4 张隔离表且 `min_reader_schema_version = 1`，升级前自动保留 `dev-lead.db.bak-v1`，可随时无损切回 v0.5.0。
