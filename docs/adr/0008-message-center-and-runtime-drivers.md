# ADR-0008: 通信中心（Message Center）、平等四端 RuntimeDriver、Antigravity 反向注册与 `channel.v1`（Schema v6）

## 状态

- **当前状态**：Accepted（已落地）
- **决定日期**：2026-12-26
- **前置依赖**：ADR-0003（SQLite WAL 内核）、ADR-0004（微内核插件底座）、ADR-0007（热路径常驻控制面）

## 背景

此前企微入站桥接直接放在 Antigravity 面板 Sidecar（`/_sidecar/wecom/inbound`）内，且依赖 `transcript-watcher` 轮询对话文件猜测回复。这套过渡方案带来四个结构性局限：
- 通信链路绑死在 Antigravity 面板生命周期上，Claude Code、Codex 与 Cursor 无法作为平等执行端接入；
- 单点 `wecom-bridge.json` 路由无法支撑多通道、多账号与多管家 M:N 绑定；
- 启发式抓取在并发轮次与多窗口场景下容易串线或漏抓；
- 跨管家自动委派缺少统一的因果链预算、防回声与离线排队边界。

## 决策

1. **Message Center 驻留 `dev-lead-service` 与 3-Socket 隔离（Schema v6）**：数据库幂等升至 `SCHEMA_VERSION = 6`（保持 `MIN_READER_SCHEMA_VERSION = 1`，升级前自动生成 `0600` 热备 `dev-lead.db.bak-v5`），新增 8 张 `mc_*` 表与 `session_bindings` 扩展列。通信中心驻留于 `dev-lead-service`，用独立后台线程单 `asyncio` 循环托管 `dev-lead-runtime.sock`（Runtime 反向注册与双向执行）和 `dev-lead-channel.sock`（鉴权后的外部通道网关），原 `dev-lead.sock` 继续专职 Hook/CLI 热路径互不阻塞；双新 UDS 均强制 `0600` 权限、同 UID 校验与 1 MiB 帧上限。
2. **平等四端 `RuntimeDriver` 与 Antigravity 反向注册 Host Driver**：新增 `core/runtime/` 统一四端调度：`AntigravityRemoteDriver`（经 `dev-lead-runtime.sock` 双向调用）、`ClaudeCLIDriver`（`claude --resume`）、`CodexCLIDriver`（`codex exec resume`）与 `CursorHookDriver`（被动 Hook 接收 + 显式 MCP 回复）。Panel Sidecar 删除过渡企微桥接与 `transcript-watcher`，瘦身为极薄 `HostDriver` 反向探针（`lib/host/`），在本地独占 `ANTIGRAVITY_LS_ADDRESS` 与 `ANTIGRAVITY_CSRF_TOKEN` 且绝不经 UDS 外传，响应 `runtime.invoke` 调 `agentapi`、`runtime.inspect` 调 `ConversationService` 并上报多窗口会话表。
3. **M:N 通道绑定、双向 `channel.v1` 与防环治理**：通道接入收敛为 `channel.v1`（`builtin.wecom-notifier` 新增 `channel.describe`/`channel.deliver` 并保留旧通知兼容；`dev-lead-service` 提供可选回环 HTTP `POST /v1/channels/wecom/inbound`，原子写 `0600` `wecom-bridge.json` 且退出校验 `pid+token` 防误删）。路由按「专属机器人 > 线程粘性 > `@管家名` 前缀 > 通道默认路由」解析，冲突或无匹配均 Fail-Closed 拒绝；同步落实 5 层 Echo Loop 防护、`rootId` 因果链预算（最大跳数 4 / 32 消息 / 12 执行 / 10 条每分钟）、有向环拦截及 `reply_expected`/`no_reply` 治理。
4. **MCP 确定归因回复与不确定态核对**：淘汰猜测式对话抓取，改由带可信 `ActorContext` 的 MCP 工具（`devlead_message_send`、`devlead_message_reply`、`devlead_message_status`、`devlead_channel_bind`、`devlead_channel_list`）完成归属校验、按 `reply_route_json` 精准回路由与一次性终态提交；离线目标保留 `queued` 不耗重试预算，不确定投递显式入 `unknown` 由 `reconcile_stale` 核对恢复。

## 放弃的备选方案与原因

- **把通信中心继续留在 Panel Sidecar 或复用 `dev-lead.sock`**：面板随宿主侧栏启停且仅限 Antigravity，无法平等承载四端；将长连接混入 `dev-lead.sock` 会拖慢 `PreToolUse` P95 ≤ 10 ms 热路径。
- **将 Antigravity `ANTIGRAVITY_CSRF_TOKEN` 上传至 `dev-lead-service` 直连宿主**：会扩大宿主凭据暴露面，反向注册 `HostDriver` 可把敏感环境变量严格留在原宿主进程内。
- **保留 `transcript-watcher` 轮询猜回复或无路由时回退固定总管**：并发多窗口下易串线，隐式全局兜底会掩盖绑定配置错误并造成误投。

## 后果与回滚代价

- **正面收益**：四端执行器地位平等且多窗口隔离，企微与后续多 IM 通道统一走 M:N 绑定与 `channel.v1` 协议，消息投递具备严格去重、确定归因与防无限互聊边界，面板 Sidecar 体积与职责显著收缩。
- **代价与约束**：启用通信能力时需运行 `dev-lead-service`，外部入站须先配置明确通道绑定；未认证 `ActorContext` 或错会话回复会被直接拒绝。
- **回滚代价**：低。`MIN_READER_SCHEMA_VERSION = 1` 保证旧读取器继续兼容，v5→v6 迁移前已自动落盘 `0600` 热备 `dev-lead.db.bak-v5`；`builtin.wecom-notifier` 完整保留原有 `notifier.deliver` 与 `panel.action` 接口。
