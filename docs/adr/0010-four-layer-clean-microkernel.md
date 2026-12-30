# ADR-0010: 四层清爽微内核物理拆分、减法清单与三道机器门禁

## 状态

- **当前状态**：Accepted（已落地）
- **决定日期**：2026-12-30
- **前置依赖**：ADR-0003（SQLite WAL 内核）、ADR-0004（微内核插件底座）、ADR-0008（通信中心）、ADR-0009（零模型召回与回合守卫）

## 背景

多轮迭代后 `core/` 膨胀至 40+ 个文件，出现四个结构性问题：
- 核心账本与守护进程、MCP、CLI、插件宿主、通信中心和客户端驱动混在同一目录，领域边界模糊；
- 私有 Hub、Outbox 同步、交付物打包、读状态锁以及插件宿主里的 5 个重型包管理模块几乎零使用，却持续抬高维护成本；
- `core/` 存在反向导入 `plugins/` 与 `hooks/`，以及写死 `sim-mgr`、`adb`、`cnb.cool`、`wb-wecom` 等业务与个人工具词的问题；
- 单文件上限曾放宽至 1000 行，缺少防回潮的机器防线。

## 决策

1. **物理拆分为四层清爽微内核**：
   - **Layer 1 `core/`（21 文件）**：纯领域微内核（SQLite WAL Schema v8、账本、硬闸门、证据门禁、规则分层、长期记忆与纯扩展点注册表 `core/extensions.py`），零反向依赖、零业务词硬编码；
   - **Layer 2 `runtime/`（40 文件）**：协议、常驻 UDS 守护进程、MCP Server、CLI、通信中心、Watchdog、快照与精简插件宿主（`runtime/plugins/`），静态禁止导入 `hooks/`、`plugins/builtin/`、`plugins/harnesses/`；
   - **Layer 3 `plugins/` + 薄 `hooks/`**：13 个内置插件（`plugins/builtin/`）、3 个扩展包（`plugins/extensions/{harnesses,recall,sync}`）、客户端安装门面（`plugins/harnesses/`）与薄运行入口（`hooks/{dev-lead-hook,service_runner,mcp_runner}.py`）；
   - **Layer 4 `panel/`（`plugins/dev-lead-panel/`）**：极薄 Node Sidecar / 独立 Web 网关与桌面三栏 / 手机 4 区受控 SDUI 前端。
2. **明确砍废清单**：删除 `core/hub*.py`、`core/outbox_sync.py`、`scripts/dev-lead-hub.sh`、`core/library.py`、`core/read_state.py`，并砍掉插件宿主 5 个重型包管理模块（`compat.py`、`staging.py`、`sync_config.py`、`sync_runner.py`、`ui_slots.py`）；将 `core/policy.py` 与 `core/utils.py` 中的个人工具词与通道入站路径统一下沉至插件清单（`httpBridge` / `inboundDir`）。
3. **建立三道机器门禁（`scripts/check-standards.py` + `scripts/standards_architecture.py`）**：
   - `--layer-deps`（AST）：禁止 `core/` 静态、越界相对或动态加载 `plugins|hooks|runtime`，禁止 `runtime/` 静态导入 `hooks|plugins.builtin|plugins.harnesses`（零豁免）；
   - `--core-terms`：禁止 `core/` 出现 15 个业务与个人工具词及其变体（零豁免）；
   - `--file-size`：恢复默认单文件上限 **≤ 500 行**，现存 29 个 507–936 行高内聚文件按精确行数锁入 `LEGACY_LINE_LIMITS` 棘轮（只减不增，涨 1 行即拦截），避免机械切碎模块。
4. **旧 macOS `launchd` plist 自愈**：`install.sh` 与 `scripts/dev-lead-service.sh start|restart` 检测到旧 plist 仍指向 `core.service` 时，自动执行 `install-launchd --load` 平滑切换到 `hooks.service_runner`。

## 放弃的备选方案与原因

- **把 29 个 501–936 行高内聚文件强行切碎到 ≤ 500 行**：会制造大量薄转发桩，破坏内聚度并拉长阅读路径，因此采用 500 行硬上限加只减不增棘轮逐步收敛。
- **仅靠人工 Code Review 约束目录边界与业务词**：缺少物理拆分与 AST 机检，后续迭代很容易重新出现反向导入和个人工具硬编码。

## 后果与回滚代价

- **正面收益**：四层边界由目录结构与 CI 门禁共同守护，`core/` 可脱离所有插件与业务词独立演进，净删数千行死代码，老用户升级常驻服务无感自愈。
- **代价与约束**：直接引用旧 `core/service.py` 或 `core/mcp_server.py` 入口的外部脚本需改用 `hooks.service_runner` / `runtime/mcp_server.py`（`core/cli.py` 保留薄兼容入口）。
- **回滚代价**：中。各阶段均为独立提交且维持 Schema v8 向下兼容（`MIN_READER_SCHEMA_VERSION = 1`），可按阶段 `git revert` 并同步调整对应门禁。
