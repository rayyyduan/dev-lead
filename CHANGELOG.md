# Changelog

All notable changes to `dev-lead` will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **`ChannelPort v1.1` Phase 1–3 全量收口：纯 7 字段入站、独立 `card_action`、渠道自管 Owner、目录短 ID 与旧兼容彻底清除（`runtime/message_center/`、`plugins/builtin/wecom-notifier/`、`scripts/standards_architecture.py`）**：
  - **Phase 1（出站流式回复与降级）**：新增 `channel_port.py`，支持 `channel.send` / `channel.reply` / `channel.update` 能力探测（3 项 `portCapabilities`）与流式占位更新；缺失入站 `message_id` 时自动降级 `channel.send` 并附有界 `> <摘要>` 引用前缀。
  - **Phase 2（目录缓存与短 ID）**：新增 `directory_store.py`（SQLite v9 `mc_owners` / `mc_chats` / `mc_users` / `mc_short_ids`），按需拉取 `channel.get_chat` / `channel.get_user` / `channel.get_messages` 并以单调短 ID（`c#`/`u#`/`r#`）注入防注入 Prompt 元信息。
  - **Phase 3A/3B（纯 7 字段收口与架构禁词加固）**：新增 `inbound_v1.py` 与 `owner_resolver.py`，HTTP 入站（`/v1/channels/<id>/inbound`）与 `channel.sock` 彻底移除过渡兼容层 `inbound_legacy_compat.py`，仅接受纯净 7 字段（`chat_id`/`chat_type`/`message_id`/`sender_id`/`mentioned`/`content` + 可选 `reply_to`，零 `meta`，非合法载荷一律返回 `422 INVALID_ARGS`）与独立 `/v1/channels/<id>/card_action` 回调；入站 `is_owner` 完全由 `owner_resolver.resolve_channel_owner`（`mc_owners` + `channel.list_owners`/`channel.get_user` TTL 缓存）Fail-Closed 裁定，不再采信入站载荷中的任何 `is_owner` 声明；`scripts/standards_architecture.py` 同步纳入旧内部协议词零容忍机检（覆盖 `core/` 与 `runtime/`）。

- **P0 工作流瘦身三件套与 `doctor` 启动 Context Bill 体检（`skills/dev-lead/SKILL.md`、`skills/dev-lead/references/*.md`、`plugins/dev-lead-panel/agents/devlead_{worker,reviewer}.md`、`hooks/dev-lead-hook.py`、`hooks/messages.py`、`runtime/context_bill.py`、`runtime/cli_handlers.py`、`runtime/mcp_server.py`）**：
  - **主技能瘦身与按需卡片拆分**：将常驻 `skills/dev-lead/SKILL.md` 从 150 行 / 30,064 B / ~9,310 tokens 压薄至 54 行 / 6,191 B / ~1,890 tokens（节省 79.7% 常驻上下文），同步精炼 4 条 Hook SSOT 恢复锚点（~984 → ~504 tokens，省 48.8%）；将低频细则按阶段拆入 `skills/dev-lead/references/{setup-guide,worker-rules,review-and-routing,advanced-ops}.md`（按需加载、不计入启动常驻）。
  - **新增专职写码代理 `devlead_worker.md` 并升级 `devlead_reviewer.md`**：`devlead_worker.md` 固化 `WHERE`/`DON'T` 白名单、先查复用、「改动审查三问」、禁提交/禁嵌套常驻监听与双文件交付，Claude Code 安装器（`devlead_*.md`）与 Antigravity 插件自动生效；`devlead_reviewer.md` 新增「实证 Blocker 铁律」（`P0/P1` 必附 `file:line` + 复现/探针证据，禁凭 `P3 Nit` 或范围外旧债打回，禁盲跑无关全仓慢测）与「1 轮收敛与分级收口」（新增 `APPROVE_WITH_NITS` 轻修直收，2 轮硬封顶转 `P#` 拍板）。
  - **对话式零废话初始化引导**：在 `references/setup-guide.md` 落地「静默探测 → 1 屏默认确认单 → 一键落盘」流程；`hooks/messages.py` 仅在零实例且未绑定引导时追加指向 `setup-guide.md` 的极简提示，对已有实例零额外 Token 开销。
  - **新增 `runtime/context_bill.py` 并接入 `doctor` 与 MCP `devlead_overview`**：复用 `core.context_builder.estimate_tokens` 零外依统计 `SKILL.md`、SSOT 恢复锚点、`preferences.md`、`local.md` 启动常驻开销与 `references/*.md` 按需开销（明确标注 `onDemand: true` 不计入 `totalStartupTokens`），超出 4,500 tok 预算时输出 `warn` 与瘦身建议。

- **白名单群免 `@` 旁听消息接收、提示区分、通用 `sender_name` 清洗与静默消费终态处理（`runtime/message_center/inbound_context.py`、`prompt_format.py`、`transports.py`、`center.py`、`dispatcher.py`、`routing.py`、`models.py`）**：
  - 在 `inbound_context.py` 新增通道无关规范化工具 `parse_inbound_trigger` / `extract_inbound_trigger` / `is_passive_inbound` / `is_passive_event` 与 `sanitize_sender_name`：支持可选 `is_mention`（严格布尔 `False`）、`trigger`（`passive_watch`/`mention`/`direct`）与发信人展示名 `sender_name`（剥离控制字符/bidi/方括号与引号防注入并限长），经 HTTP Bridge 与 `channel.sock` 透传写入 `origin`（仅显式旁听、有合法 `trigger` 或非空 `sender_name` 时写入，老载荷零噪音、SQLite Schema v8 零迁移）。
  - 在 `prompt_format.py` 清晰区分旁听消息与真 `@`：旁听消息在群备注之后、引用块/正文之前渲染 `[旁听消息 · 未@机器人，默认静默记录，仅需介入时再回复]`，底部元数据行自然追加 `trigger=passive_watch is_mention=false`（非空且异于 ID 时附加 `sender=...`），非旁听消息与既有 T30 输出保持 100% 逐字一致。
  - 在 `routing.py` 为旁听消息关闭正文 `@prefix` 跨群/错误匹配，防止群成员互相 `@` 触发 `NO_ROUTE` 或跨群劫持并完整保留原文；同时保留 `reply_policy="reply_expected"` 与 `reply_route`，目标管家确需介入时仍可凭 `replyToken` 调用 `comm reply` 回群。
  - 在 `dispatcher.py` `reconcile_stale()`（含 `hook.passive` 过期收尾）中对旁听消息静默转 `idle` 超过 `idle_grace_ms` 后按 `completed` 正常完结，绝不误报 `INVOCATION_ORPHANED` 失败。

- **`dispatch` / `handoff` 统一接入消息中心唤醒、新增 MCP `devlead_task_dispatch` 与 Hook 原子消费 `mc_deliveries`（`runtime/message_center/task_dispatch.py`、`hooks/mc_passive_drain.py`、`runtime/cli.py`、`runtime/cli_handlers.py`、`runtime/message_center/rpc.py`、`runtime/service.py`、`runtime/mcp_server.py`、`hooks/dev-lead-hook.py`）**：
  - 新增 `runtime/message_center/task_dispatch.py` 统一封装 `dispatch` 与 `handoff`：保留 `tasks` 建单/转单、`ext_ref` 活跃防撞单、`events` 审计与 `state.md` 投影，不再双写旧 `inbox` 避免重复投递；存在宿主会话 env / `--session-id` 时按 `session_bindings` Fail-Closed 校验发送者身份，纯人工 CLI 无 session env 保持兼容。
  - 默认优先经 UDS `dev-lead.sock`（新增 `comm_task_dispatch` / `comm_task_handoff` RPC，`service.py` `_op_cli` 与本地 CLI 行为完全一致）触发常驻 `dev-lead-service` 立即主动唤醒在线 Antigravity / Claude Code / Codex 目标会话并返回 `messageId` / `requestId` / `deliveryState` / `wokeTarget`；常驻服务离线或显式 `--no-wake` 时原子降级本地落入 `mc_deliveries(state='queued')`。
  - 新增原生 MCP 工具 `devlead_task_dispatch`（支持 `from_lead`、`to_lead`、`title`、`body`、`ext_ref`、`depends_on`、`code`、`task_type`、`task_id`、`reply_expected`），与 CLI `dispatch` 共享同一内核。
  - 新增 `hooks/mc_passive_drain.py` 并接入 `hooks/dev-lead-hook.py` `_drain_inbox_msg()`：采用只读快路径 + `BEGIN IMMEDIATE` 条件 CAS 原子认领归属当前实例的待投递 `mc_deliveries`（覆盖离线排队、服务停机与 Cursor `PASSIVE_RECEIVE_ONLY` 目标），签发绑定 `session_id` 的一次性 `replyToken` 并复用 `prompt_format.py` 注入上下文（Fail-Open，与旧 `inbox` / `decision_deliveries` 共存且绝不重复投递）。

### Changed

- **GitHub Pages 官网首页与在线说明书全量同步（`site/src/**`、`docs/manual/**`）**：
  - 全面刷新 `site/src/landing.{html,css,js}` 与 `site/src/docs.js`，清理过时的 Schema v5、五层控制面、已砍废的私有 Hub / Outbox / `dev-lead-hub.sh` 与 12 插件描述，同步为 `ADR-0010` 四层清爽微内核（SQLite WAL v8、21 文件 `core/`、18 个本地 MCP 工具、13 个内置插件 + 3 扩展包、≤ 500 行棘轮与三道机器门禁）、54 行极薄 `SKILL.md` 与 `doctor` Context Bill（~2,884 tok）、对话式 1 屏建档、专职三代理（`scout`/`worker`/`reviewer`）1 轮收敛审校、Message Center 统一派单唤醒与 `mc_passive_drain`、企微群聊上下文治理（`conv`/`label`/`quote`/`is_owner`/`passive_watch`/`comm bind`）、恢复保底置顶 `instance.rules_md` 以及面板统一任务状态清单。
  - 查漏补缺 `docs/manual/{02,03,04,05,README}.md`：修正 `03-workflows.md` 遗留 `core/plugins/` → `runtime/plugins/`、补齐 18 个 MCP 工具表与内置 13 插件表缺失的 `builtin.wecom-notifier`，并同步 `02-quickstart.md`、`04-panel.md`、`05-ops-and-standards.md` 中 `dispatch` 唤醒、统一任务清单、恢复置顶 `rules_md` 与企微群直绑/引用防伪造/`is_owner` 说明。

- **四层清爽微内核物理拆分、三道机器门禁、500 行棘轮与旧 `launchd` plist 自愈（`core/`、`runtime/`、`plugins/extensions/`、`scripts/check-standards.py`、`install.sh`、`scripts/dev-lead-service.sh`、`docs/adr/0010-four-layer-clean-microkernel.md`）**：
  - 将仓库重构为 **Layer 1 `core/`（21 文件纯领域微内核）← Layer 2 `runtime/`（40 文件协议/常驻 UDS 服务/MCP/通信中心/精简插件宿主）← Layer 3 `plugins/` + 薄 `hooks/`（13 个内置插件、3 个可插拔扩展包 `harnesses`/`recall`/`sync`、`hooks/service_runner.py`）← Layer 4 `panel/`** 四层结构；删除零调用的 `core/hub*.py`、`core/outbox_sync.py`、`scripts/dev-lead-hub.sh`、`core/library.py`、`core/read_state.py` 以及插件宿主 5 个重型包管理模块，并将个人工具词与通道入站路径下沉到插件清单。
  - 建立三道零外依机器门禁：AST 依赖方向检查（`--layer-deps`，零豁免禁止 `core/` 导入 `plugins|hooks|runtime` 及 `runtime/` 静态导入 `hooks|plugins.builtin|plugins.harnesses`）、核心业务词禁令（`--core-terms`，零豁免禁止 15 个业务与个人工具词进入 `core/`），以及单文件红线恢复为 **≤ 500 行**（现存 29 个 507–936 行高内聚文件按精确行数锁入 `LEGACY_LINE_LIMITS` 只减不增棘轮，涨 1 行即拦截）。
  - `install.sh` 与 `scripts/dev-lead-service.sh start|restart` 新增旧 macOS `launchd` plist 自愈：检测到 `~/Library/LaunchAgents/com.dev-lead.service.plist` 仍指向 `core.service` 时，自动调用 `install-launchd --load` 原地升级到 `hooks.service_runner`；补齐 `core/store.py` `upsert_instance` 透传 `conn=conn` 与 `runtime/` 旧文案清理，并新增 [ADR-0010](./docs/adr/0010-four-layer-clean-microkernel.md) 与全量文档同步。

- **上下文阶梯水位提醒与长任务控耗纪律（`hooks/dev-lead-hook.py`、`core/service.py`、`skills/dev-lead/SKILL.md`、`docs/manual/05-ops-and-standards.md`）**：
  - 将 Hook 上下文水位提醒升级为阶梯式机制：达 `DEV_LEAD_TOKEN_WARN`（默认 `150k`）先发轻提醒；达 `DEV_LEAD_TOKEN_HANDOFF`（默认 `250k`）升级为强提醒并同步向模型注入高水位提示，引导本轮收尾后执行 `/compact` 或 `devlead_sessions(action="handoff")` 换班，之后每再增 `100k` 补提一次，压缩后自动重置，避免单次忽略后在 400k–500k 高水位反复触发缓存失效重算。
  - 更新 `SKILL.md` 与 `FALLBACK_RECOVERY_RULES` 调度规范：明确开发与模拟器/录屏验证分阶段拆短代理、QA 回归按单拆分短代理、`qa-*` 与 `swarm(action="add")` 显式指定合适模型档位，以及长日志命令优先走 `devlead_run_evidence` 或精简输出参数。

- **总览重构为统一任务状态清单（`core/snapshots.py`、`core/task_titles.py`、`plugins/dev-lead-panel/`、`skills/dev-lead/SKILL.md`）**：
  - `build_overview_snapshot` 在每个实例下新增以任务为核心的 `tasks` 列表（收录全部活跃任务 + 最近 5 条终态任务，另附 `completedTaskCount` 历史已完成总数），保留原有 `inProgress` 与 `recentSummaries` 字段以完全兼容旧调用方。
  - 按确定性状态机输出 6 类清晰人话状态：`待确认`（附 `待验收`/`待拍板`/`疑似停滞`/`等前置` 提示）、`处理中`、`未处理`、`失败`、`已完成`、`已取消`，并按紧急度与更新时间稳定排序；标题优先取 `short_title` 否则原 `title`，两者不同时另附 `fullTitle` 供展开查看。
  - 将 `reports/*.summary.md` 按结构化关联（`summary_path` → 精确编号 → 最长前缀）挂载回所属任务的 `reports` / `latestSummary`，仅将找不到任何归属任务的独立报告收入 `orphanSummaries`（最多 4 条）。
  - 侧栏面板「在途总览」移除割裂的「进行中」与「最新简报」原始文件名区块，改为单一「任务」清单：左侧状态胶囊 + 亮白任务标题，右侧弱化任务编号、相对时间与 `看简报`/`看详报` 快捷入口；点击任务行可展开完整描述、纯文本简报正文与多份关联报告胶囊；未归属报告默认折叠为底部一行「其他未归属报告」。
  - 精简建单规范（`SKILL.md`、`core/cli.py`、`core/mcp_tools.py`）：直接把 `title` 写成 6–14 字一眼看懂的人话短标题，长背景写进简报/详报，`--short-title` 保留向后兼容。

### Added

- **任务显式小标题、简报结构化关联与清爽总览展示（Schema v8，`core/task_titles.py`、`core/schema.py`、`core/store.py`、`core/snapshots.py`、`core/watchdog.py`、`plugins/dev-lead-panel/`）**：
  - 数据库幂等升级至 Schema v8（维持 `MIN_READER_SCHEMA_VERSION = 1`，升级前自动热备 `dev-lead.db.bak-v7`），为 `tasks` 表新增可选列 `short_title TEXT NOT NULL DEFAULT ''`；`core/cli.py task create|update` 新增 `--short-title`，MCP `devlead_task_capture` / `devlead_task_update` 同步支持可选 `short_title`（建单时由大管家直接填写 4–10 字简短小标题，自动折叠空白并限长 ≤ 32 字符，缺省向后兼容）。
  - 新增极简纯结构化模块 `core/task_titles.py`（零自然语言词表、零硬编码中英文枚举）：提供 `normalize_short_title`、`strip_markdown_inline`（仅剥除 Markdown 语法符号且保护标识符下划线）与 `enrich_recent_summaries`（按 `summary_path` 精确文件名 → `code` 精确匹配 → 最长 `code` 前缀匹配关联 SQLite `tasks` 且不跨绑不同数字兄弟，未命中时仅提取标准 `# ` 标题行，并输出去符号的 `cleanPreview`）。
  - `evaluate_instance_health` 直接透传显式 `shortTitle`（留空时不篡改原 `title`），`build_overview_snapshot` 为 `recentSummaries` 补充 `shortTitle`、`taskCode`、`taskTitle` 与 `cleanPreview`（原字段 100% 兼容）；面板「进行中」有 `shortTitle` 时高对比聚焦展示、无则原样展示 `title`，「最新简报」展示 `shortTitle || taskTitle` 并由 CSS 窄栏优雅省略与去符号摘要呈现，手机端控制台同步优先展示 `shortTitle`。

### Fixed

- **侧栏面板双主题文字清晰度、对比度与卡片边界打磨（`plugins/dev-lead-panel/sidecars/panel/styles/*.css`）**：
  - 重构 `styles/tokens.css` 暗色与亮色双主题文字与表面层级：新增高可读正文令牌 `--fg-body`（暗色 `#f5f6f8`、亮色 `#181b22`），同步拉升 `--fg`（暗色 `#ffffff`、亮色 `#111318`）、`--fg-secondary`（暗色 `#e2e5ec`、亮色 `#333945`）、`--fg-muted`（暗色 `#b8becb`、亮色 `#525968`），并增强纯黑底（兼容宿主 `--background`）下的卡片表面色差、选项底色 `--option-bg`、行内代码底色与边框（`--hairline` / `--border`），全层级对比度稳超 WCAG AAA/AA 门槛。
  - 全面排查并修复 12 份样式表中正文发灰与 `opacity` 叠暗问题：决策正文 `.decision-body`（14px / 1.68 行高，补齐 `strong` 与行内 `code` 样式）、选项卡片 `.option-select-btn`、简报正文 `.ov-summary-preview`、Markdown 详报 `.md-view` 与手机决策卡正文 `.mobile-card-brief` 统一改用 `--fg-body`；输入框占位符显式声明 `opacity: 1`；顶部 Tab、左侧队列栏、下拉菜单、插件卡与操作按钮同步提升清晰度与边界质感，并在 `tests/test_frontend.mjs` 新增双主题 WCAG 对比度与 `--fg-body` 绑定护栏测试。

- **Antigravity 侧栏面板防白屏、经典脚本打包与 Sidecar 热重载自愈（`plugins/dev-lead-panel/sidecars/panel/`）**：
  - 根治 Antigravity Desktop App 侧栏在 `plugin://` 不透明源 / `blob:` 帧下拦截 `<script type="module">` 导致的白屏：新增零外部依赖打包模块 `lib/http/client-bundle.mjs` 与 `GET /app.bundle.js` 路由，保留 `app.js` 与 21 个 `client/*.js` 原生 ESM 源码模块化不变，按 `mtimeMs+size` 缓存合并为单一严格模式经典 IIFE 脚本；`index.html` 改为经典 `<script id="panel-app-script" src="/app.bundle.js"></script>`（单次拉取、兼容全协议环境、不支持语法 Fail-Closed 报错）。
  - 新增外置经典非模块启动守卫 `/boot-guard.js`（零内联 `<script>`，兼容严格 CSP）与默认可见的轻量引导态 `#boot-state`，拦截脚本加载失败（动态展示失败脚本路径与当前协议）、顶层未捕获异常、未处理拒绝（自动脱敏 `token=` / `access_token=`）及 5 秒启动超时，并提供一键「重试」/「重新加载」；`#boot-state` 与业务视图严格互斥，避免首屏前切视图或缩放窗口导致双视图同屏残留。
  - `client/api.js` 为 `sidecarFetch`（默认 12 秒，豁免 `keepalive`，联动外部 `opts.signal`）与 `checkHealth`（默认 5 秒）补齐 `AbortController` 超时保护，全部接口错误均挂载 `err.status`；`sse.mjs` `connected` 事件附带服务端 `pid`，前端连续断连时自动探测 `/health` 比对 `pid`。
  - 新增 `client/boot-recovery.js` 接入桌面端与移动端控制器：首屏成功前禁止 `silent: true` 吞错；读路径遇 `401` 先并发去重尝试一次宿主凭据无感刷新再重试，刷新不可用或写操作/移动端遇 `401` 一律强制展示「面板服务已重载，请点击刷新恢复连接」并提供一键刷新恢复入口。

- **企业微信群聊自动原群回复与单聊兼容（`core/message_center/`、`plugins/builtin/wecom-notifier/bin/`）**：
  - 企微入站（`POST /v1/channels/wecom/inbound` 与 `dev-lead-channel.sock`）按 `conversation_id` → `chatid` → `from_userid` 顺序解析会话标识，校验并透传 `chattype`（`single`/`group`/`direct`），拦截超长、控制字符及非法枚举值；`from_userid` 继续作为发送者身份用于回声防护与元信息记录，不再与群 `chatid` 混用。
  - `MessageCenter` 在 `reply_route` 与 `origin` 中保真写入群 `destination`/`conversationId` 及 `chatType`，并通过 `build_channel_destination` 统一传给 `builtin.wecom-notifier`；`channel.deliver` 将有效目标透传为 `wb-wecom` `/v1/send/report` 的 `chatid`（群聊回原群、单聊回原会话、`destination` 为空时省略 `chatid` 由 `wb-wecom` 回落 `owner_userid`），异步事件通知 `notifier.deliver` 行为不变。

### Added

- **零模型跨会话召回、纯内存回合守卫、记忆墓碑、交付物索引、读状态 CAS 与 Sidecar 安全热重载（Schema v7，`core/schema_extensions.py`、`core/memory_guard.py`、`core/transcript_search.py`、`core/turn_guard.py`、`core/library.py`、`core/read_state.py`、`hooks/dev-lead-hook.py`、`core/gate.py`、`core/service.py`、`install.sh`）**：
  - **Schema v7 与 `core/schema_extensions.py` 拆分**：将 v6 通信中心 DDL 与 v7 增量表迁至 `core/schema_extensions.py`（原 `core/schema.py` 重导出保持兼容且行数回落至安全水位），数据库幂等升至 `SCHEMA_VERSION = 7`（维持 `MIN_READER_SCHEMA_VERSION = 1`，升级前自动热备 `dev-lead.db.bak-v6`），新增 `memory_tombstones`、`transcript_cursors`、`transcript_messages` + `transcript_messages_fts` 与 `read_states`。
  - **长期记忆守卫（`core/memory_guard.py`）**：提供遗忘墓碑防火墙（阻断已拒绝/已遗忘记忆按内容哈希或 `source_ref` 复活）、单条 240 Token 硬上限、敏感凭据检测拒录、重复/冲突告警、确定性用户纠偏信号抽取与基于 `meta_kv` 的日频整理门禁。
  - **跨会话转录检索与 `PreTurn` 零模型召回接线（`core/transcript_search.py`、`hooks/dev-lead-hook.py`）**：绑定会话收到新用户输入时，`_handle_pre_turn` 以 ≤15 ms 时间预算增量同步当前 `transcript_path` 并执行 `precheck_recall()`（实体优先遮罩抽词、稀缺度过滤、排除当前会话防自匹配），命中后 Fail-Open 注入 ≤400 Token `[dev-lead 历史线索]` 指针（截断标明 `(原文 N 字)`），同时重置本轮预算并在明确用户纠偏信号命中时附 1 行轻量记忆候选建议；新增两段式 `search`/`read` MCP 工具与 CLI 命令。
  - **纯内存回合预算与首轮重活提醒接线（`core/turn_guard.py`、`core/gate.py`、`core/service.py`）**：`DevLeadServiceServer` 托管单例有界 LRU `TurnBudgetTracker` 并新增 `turn_guard_reset` / `turn_guard_status` / `pre_tool_use` UDS RPC；`evaluate_pre_tool_use` 在全部核心硬闸门、插件门禁与硬策略 `ALLOW` 后执行纯内存检查（<0.1 ms、零 DB 写锁），默认 `soft` 模式仅返软提示，设 `DEV_LEAD_TURN_GUARD=hard` 可开启硬拦。
  - **交付物索引、只读诊断打包、安全清理与读状态乐观锁（`core/library.py`、`core/read_state.py`）**：支持统一索引 `reports/` 与 `evidences`、7 天分级只读诊断包（硬时间预算超时写入 `pending[]`、`lstat()` 拒符号链接逃逸）、默认 `dry_run=True` 且硬保护活跃任务/租约的清理，以及带 `base_revision` CAS 与 `MAX(observed_through_ms)` 跨端高水位的读状态管理（单行 ≤256 KiB）。
  - **`install.sh` 面板 Sidecar 安全热重载与架构文档（`install.sh`、`docs/adr/0009-bunny-recall-guard-and-library.md`、`docs/manual/05-ops-and-standards.md`、`skills/dev-lead/SKILL.md`）**：安装/刷新收尾新增幂等 `reload_panel_sidecar()`，按 `lsof -a -p <pid> -d cwd` 精确校验面板目录后向 `Antigravity Helper` / `node server.mjs` 发送 `SIGTERM` 触发 Antigravity `restart_policy: always` 热重载，并提供 `--no-reload-sidecar` 开关；新增 [ADR-0009](./docs/adr/0009-bunny-recall-guard-and-library.md) 并同步更新运维手册与 Skill MCP 工具清单。

- **通信中心（Message Center）、平等四端 `RuntimeDriver`、Antigravity 反向注册 Host Driver 与 `channel.v1`（Schema v6，`core/message_center/`、`core/runtime/`、`plugins/dev-lead-panel/sidecars/panel/lib/host/`、`plugins/builtin/wecom-notifier/`）**：
  - **Schema v6 与零外依通信中心内核（`core/schema.py`、`core/message_center/`）**：数据库幂等升至 `SCHEMA_VERSION = 6`（保持 `MIN_READER_SCHEMA_VERSION = 1`，升级前经 `conn.backup()` 自动落盘 `0600` 热备 `dev-lead.db.bak-v5`），新增 8 张 `mc_*` 表与 `session_bindings` 扩展列（`binding_kind` / `invocation_id` / `grant_expires_at_ms`）；支持 M:N 通道绑定路由（专属机器人 > 线程粘性 > `@管家名` 前缀 > 通道默认路由，冲突/无匹配均 Fail-Closed 返回 `AMBIGUOUS_ROUTE`/`NO_ROUTE`）、5 层 Echo Loop 防护、`rootId` 因果链预算（默认跳数 4 / 32 消息 / 12 执行 / 10 条每分钟）与有向环拦截、`reply_expected`/`no_reply` 治理、`claim_epoch` 乐观锁、离线入队不耗重试预算以及 `unknown` 不确定投递的 `reconcile_stale` 核对。
  - **3-Socket 隔离与平等四端 `RuntimeDriver`（`core/message_center/transports.py`、`core/runtime/`）**：Message Center 驻留 `dev-lead-service`，以独立后台线程单 `asyncio` 事件循环并发托管 `dev-lead-runtime.sock`（Runtime 反向注册、会话上报、心跳与双向 `runtime.invoke`/`runtime.inspect`）、`dev-lead-channel.sock`（鉴权后的外部通道网关，双 UDS 均设 `0600` + 同 UID 校验 + 1 MiB 帧上限）与可选回环企微兼容入站 `POST /v1/channels/wecom/inbound`（原子写 `0600` `wecom-bridge.json`，退出校验 `pid+token` 防误删），原 `dev-lead.sock` 热路径互不干扰；新增平等四端驱动 `AntigravityRemoteDriver`、`ClaudeCLIDriver`、`CodexCLIDriver`、`CursorHookDriver` 及多窗口不覆盖的 `RuntimeRegistry`。
  - **Antigravity 极薄反向注册 `HostDriver` 与清理旧桥接（`plugins/dev-lead-panel/sidecars/panel/lib/host/`）**：新建纯 Node UDS 探针（`agentapi.mjs`、`conversation-service.mjs`、`runtime-client.mjs`、`driver.mjs`），在本地独占 `ANTIGRAVITY_LS_ADDRESS` 与 `ANTIGRAVITY_CSRF_TOKEN` 零外传，向 `dev-lead-runtime.sock` 反向注册并响应调用；彻底移除原 Sidecar 过渡企微桥接（`/_sidecar/wecom/inbound`、`wecom-bridge-*`、`wecom-ipc-client.mjs`、`wecom-reply-format.mjs`）与猜测式 `transcript-watcher.mjs`。
  - **企微 `channel.v1` 双向适配、MCP 确定归因与架构文档（`plugins/builtin/wecom-notifier/`、`skills/dev-lead/SKILL.md`、`docs/`）**：`builtin.wecom-notifier` 升至 `1.1.0` 并模块化拆分为 `formatting.py` / `ipc.py` / `run.py`，保留 `notifier.deliver` 与 `test_ping` 兼容并新增 `channel.describe` 与 Fail-Closed 的 `channel.deliver`；补充 MCP 通信工具（`devlead_message_send` / `devlead_message_reply` / `devlead_message_status` / `devlead_channel_bind` / `devlead_channel_list`）与 `comm` CLI 运维说明，新增 [ADR-0008](./docs/adr/0008-message-center-and-runtime-drivers.md) 并同步更新 `docs/manual/05-ops-and-standards.md`。

- **内置企微异步通知插件 `builtin.wecom-notifier` 与企微双向桥接文档（`plugins/builtin/wecom-notifier/`、`tests/test_wecom_notifier.py`、`docs/manual/05-ops-and-standards.md`）**：
  - 新增零外部依赖内置 `notifier.v1` 插件 `builtin.wecom-notifier`（`dev-lead-plugin.json` + `bin/run.py`，`subprocess_stdio`、`fail_open`），订阅 `decision_created`、`task_completed`、`task_stalled` 与 `patrol_alert` 事件，并向面板「在途总览」贡献 `wecom-notifier-health` 状态卡与 `test_ping` 白名单动作。
  - 运行时按需读取本机 `~/.config/workbuddy-app-tools/wecom.json`（支持 `DEV_LEAD_WECOM_CONFIG` / `WB_WECOM_CONFIG_DIR` / `DEV_LEAD_WECOM_IPC_URL` 与 `DEV_LEAD_WECOM_NOTIFY=0` 覆写），配置或 `ipc_token` 缺失时礼貌返回 `skipped` 且不触发熔断；强制校验回环地址（仅放行 `127.0.0.1` / `localhost` / `::1`）防止 SSRF 与凭据泄漏；通过 `urllib.request.ProxyHandler({})` 绕过系统代理直连本机 `/v1/send/report`（`format: "markdown"`），自动剥离 KaTeX 语法、按 UTF-8 字节安全截断至 ≤ 4000 字节，并对所有异常文案脱敏抹除 `ipc_token`。
  - 新增 `tests/test_wecom_notifier.py`（本地 `ThreadingHTTPServer` 桩服务验证 Bearer 鉴权、代理绕过、非回环拦截、配置缺失 `skipped`、CJK/Emoji 超长 UTF-8 截断、token 脱敏，以及隔离 `--home` 下 `plugin sync` / `plugin doctor` / `pump_events` / `test_ping` 闭环），并同步更新 `docs/manual/05-ops-and-standards.md` 的企微双向桥接与插件清单说明。

- **记忆候选晋升、连续失败换思路、Teardown 租约核对与派单审查纪律（`core/memory.py`、`core/watchdog.py`、`core/store.py`、`core/verification.py`、`skills/dev-lead/SKILL.md`）**：
  - **记忆 `candidate` 候选态与显式晋升**：`core/utils.py` 与 `core/schema.py`（自动无损兼容迁移存量 v5 `memories` 表约束）允许 `"candidate"` 状态；`distill_task_memory` 默认写入 `"candidate"`（传 `auto_promote=True` 可直接生效），`search_memories` 默认仅召回 `active`（传 `include_candidates=True` 可检索候选）；新增 `promote_memory`（`candidate` → `active`）与 `reject_memory`（`candidate` → `archived`），CLI `core/cli.py memory` 新增 `promote`/`reject`/`candidates` 与 `distill --auto-promote`，MCP `devlead_memory_add` 支持可选 `candidate: boolean`。
  - **连续失败换思路提示**：`core/store_runs.py` 在 `finish_run(status="failed")` 与跨 `start_run` 间连续记录失败次数（`succeeded` 或 `progress` 时清零）；`core/watchdog.py` 在最新 `task_runs.consecutive_errors >= 2` 时附带 `"pivotRecommended": true` 与人话 `pivotHint`（`>= 3` 提示先列出已排除路径再续派），`< 2` 时保持零噪音。
  - **显式 Teardown 资源核对**：`core/store.py` `complete_task` 结单时自动释放当前任务自身的 `("task", task_id)` 活跃租约；`complete_task` 与 `core/verification.py` `build_task_receipt` 同步核对同 `lead_name` 下未释放的活跃 `device` / `worktree` 租约，存在遗留时显式返回 `remainingLeases` 与 `teardownWarning`。
  - **派单边界、改动审查三问与独立复核**：`skills/dev-lead/SKILL.md`（同步 `hooks/dev-lead-hook.py` `FALLBACK_RECOVERY_RULES`）要求写码/重构派单必带 `WHERE` 可写白名单与 `DON'T` 禁区，写码详报附「改动审查三问」（对外接口与调用方 / 空值与边界 / 根治还是临时绕过，范围外技术债只记不改），并禁止子代理嵌套拉起常驻后台监听；`plugins/dev-lead-panel/agents/devlead_reviewer.md` 将「改动审查三问」纳入默认核查项并支持异构模型复核；同步更新 `docs/manual/03-workflows.md`。

- **原生客户端扩展全景打通：零外依本地 MCP Server、统一会话 PA 与专职 Subagents（`core/mcp_server.py`、`core/mcp_tools.py`、`core/sessions_pa.py`、`plugins/harnesses/mcp_config.py`、`plugins/dev-lead-panel/agents/`）**：
  - 新增零外部依赖本地 MCP Server `core/mcp_server.py`（JSON Schema 拆分至 `core/mcp_tools.py`）与启动脚本 `scripts/dev-lead-mcp.sh`：支持 NDJSON 与 `Content-Length` 双帧及 `2024-11-05` / `2025-03-26` / `2025-06-18` 协议版本协商，优先复用常驻 UDS `dev-lead-service`、停服自动回退直连 `core/`；提供 10 个强 Schema 工具（`devlead_overview`、`devlead_task_capture`、`devlead_task_update`、`devlead_task_complete`、`devlead_decision_open`、`devlead_decision_resolve`、`devlead_run_evidence`、`devlead_memory_search`、`devlead_memory_add`、`devlead_sessions`）与 2 个原生资源（`devlead://overview`、`devlead://lead/{lead}/context`）。
  - 新增统一会话全景 PA `core/sessions_pa.py` 与 CLI `core/cli.py session list|handoff|archive-done`（`"session"` 纳入内核保留命令）：基于 `urllib.request` 对接 Antigravity Connect HTTP+JSON `ConversationService`，与 SQLite `instances`/`tasks`/`decisions`/`session_bindings` 交叉对齐输出 5 类会话状态（`running`/`waiting_decision`/`stalled`/`archivable`/`orphan`），支持 ≤2,500 Token 胶囊一键 `handoff` 及默认 `dry_run=true` 的 `archive-done`；缺少 `ANTIGRAVITY_LS_ADDRESS` 或服务不可达时优雅降级纯 SQLite 视角（`hostApiAvailable: false`）。
  - 在 `plugins/dev-lead-panel/agents/` 固化 2 份原生专职 Subagent 定义（`devlead_scout.md` 只读检索与根因排查、`devlead_reviewer.md` 独立代码审查与验收复核），内置双文件交付协议与诚实验证红线。
  - 新增无损安装注册模块 `plugins/harnesses/mcp_config.py` 并接入 `install.sh`（新增 `--no-mcp` 开关）、`uninstall.sh` 与 `update.sh`：仅为 Antigravity（`~/.gemini/config/mcp_config.json`）、Cursor（`~/.cursor/mcp.json`）与 Claude Code（`~/.claude.json`）管理 `mcpServers["dev-lead"]` 单一键，安装 Claude Code 时同步软链 `devlead_{scout,reviewer}.md` 至 `~/.claude/agents/`，卸载干净仅移除 `"dev-lead"` 与 `devlead_*.md`，不改动用户既有配置。
  - 新增全覆盖集成测试 `tests/test_native_extensions.py`（真实 stdio 子进程双帧握手 + 10 工具与 2 资源 + UDS 复用 + Mock `ConversationService` 5 类分类/换班/归档/降级 + Frontmatter 与三端无损安装卸载）。

- **结构化长期记忆 `memories`、中英文高召回 SQLite FTS5 与工业级规模验证（Schema v5，`core/memory.py`、`core/cli_memory_handlers.py`）**：
  - 数据库幂等升至 `SCHEMA_VERSION = 5`（保持 `MIN_READER_SCHEMA_VERSION = 1`，升级前经 `conn.backup()` 自动落盘 `0600` 热备 `dev-lead.db.bak-v4`），新增 `memories` 表（`scope`/`project_id`/`lead_name`/`kind`/`source_ref` 强校验非空/`valid_until_ms`/`superseded_by`/`status`/`search_tokens`）与 FTS5 虚拟表 `memories_fts`，并为 `tasks(lead_name, status, created_at_ms, id)` 补齐热查询复合索引。
  - 新增零依赖中英文混合检索模块 `core/memory.py`：`tokenize_for_fts` 保留英文标识符拆分并为连续中文生成 CJK bigram 与单字回退；`add_memory` 强制校验非空 `source_ref` 并按隐私分域写入 `outbox_events`；`supersede_memory` 单事务创建新记忆并替代旧记忆；`search_memories` 按作用域、有效期与非替代态过滤后经 BM25 排序，硬控单次召回总预算 **≤ 500 Token**；`distill_task_memory` 支持验收归档时显式沉淀带 `task:<id>` 来源的长期经验。
  - 接入 `core/context_builder.py`（`context.build` 按需召回 ≤ 500 Token 相关记忆，总上下文仍硬控 ≤ 2,500 Token）与 CLI `core/cli.py memory add|search|supersede|list|distill`（`"memory"` 纳入内核保留命令，并在 `core/cli.py doctor` 输出 `activeMemories` 计数）。
  - 瘦身插件同步热路径：`core/plugins/runner.py` 仅查 SQLite 活跃状态行（零工作区插件目录扫描），`plugins/harnesses/registry.py` 命中内置 Harness 时直接走内存缓存；新增 [ADR-0007](./docs/adr/0007-industrial-control-plane-and-memory.md) 记录 W1–W5 五层蓝图与刻意不做清单。
  - 新增 `tests/test_memory_and_scale.py`：12 组中英文混合查询 Top-5 召回率达 100%；100,000 条历史任务热查询与 50,000 条记忆 FTS5 查询 30 次 P95 均远低于 100 ms。

- **云端私有共享协调服务、增量 Outbox 同步、跨机 `Lease(epoch)` 与手机 4 区极简决策台 PWA（`core/hub.py`、`core/outbox_sync.py`、`core/notifications.py`、`plugins/dev-lead-panel/`）**：
  - 新增零外部依赖、零大模型的私有共享协调服务 `core/hub.py`（拆分为 `hub.py` / `hub_store.py` / `hub_mobile.py`，基于 `ThreadingHTTPServer` + 独立 SQLite WAL `hub.db`），全端点强制 Bearer Token 鉴权（`hmac.compare_digest` 常量时间比对），提供 `/api/v1/health`、`/api/v1/events/push`（按 `event_id` 幂等落库 + 过期 `epoch` 返回 `409 LEASE_EXPIRED`）、`/api/v1/events/pull`、`/api/v1/events/stream`（SSE）、`/api/v1/leases`（`acquire`/`renew`/`release` 跨机独占抢占）、`/api/v1/mobile/overview`、`/api/v1/mobile/decisions/submit|undo` 与 `/api/v1/notifications`。
  - 新增开发机侧增量 Outbox 同步与三级隐私分域过滤 `core/outbox_sync.py`（支持 `local_only` 永不出机、`metadata_only` 仅同步脱敏标题/状态/计数/时间、`shared` 同步便携协作字段）；任何域下均强制剥离源码片段/diff、完整对话 transcript、全量日志、本机绝对路径（`workspace`/`owner_cwd`）、`local.md` 与受保护设备 UDID；接入 CLI `core/cli.py hub serve|status|push|pull|sync|lease-acquire|lease-release|domain-set` 与管理脚本 `scripts/dev-lead-hub.sh`（支持 `start`/`stop`/`restart`/`status`/`install-systemd`）；原 `sync.v1` 继续保留并明确定位为离线备份与迁移工具。
  - 新增高信噪比合并通知引擎 `core/notifications.py`：仅对「待我决定（`decision_waiting`）」「运行异常/停滞（`run_exception`）」「待我验收（`ready_for_review`）」三类事件产出提醒，常规推进静默；按 `task_id + event_type + state_version` 去重并按类折叠计数，任务恢复正常或拍板解决后自动撤回未读通知。
  - 升级面板为手机端 4 区极简决策台 PWA（新增 `manifest.webmanifest`、`styles/mobile.css`、`client/mobile-model.js`、`client/mobile-controller.js`、`client/render-mobile.js`）：视口 `< 720px` 或附带 `?view=mobile` 自动切换（支持与桌面三栏自由互切，手机端不放聊天写码框），聚焦「待我决定（10 秒决策卡、≤3 行背景、推荐理由、≥44px 触控按钮、服务端 5 秒撤回与投递回执、弱网同 `requestId` 幂等重试）」「出现异常」「待我验收（证据级别徽章 + 详报预览）」与默认折叠的「全部在途任务」四区，实测桌面 1440×900 与手机 390×844 深浅主题零控制台报错、零横向溢出。

- **热路径常驻控制面、Go 原生 Hook、硬预算上下文与结构化权限引擎（`core/service.py`、`native/dev-lead-hook/`、`core/context_builder.py`、`core/policy.py`）**：
  - 新增本机常驻 UDS 控制面 `core/service.py`（基于标准库 `ThreadingUnixStreamServer` + 预热线程池与 SQLite WAL 连接池，监听 `0600` 权限 `<home>/dev-lead.sock`，写 `<home>/.service.pid`，支持 `SIGINT`/`SIGTERM` 优雅清理与单行 NDJSON RPC：`health`/`hook`/`gate`/`context_build`/`policy_eval`/`cli`/`shutdown`）；新增 `python3 core/cli.py service serve|status|stop` 与管理脚本 `scripts/dev-lead-service.sh`（支持 `start`/`stop`/`restart`/`status`/`install-launchd`/`install-systemd`）。
  - 新增零外部依赖 Go 原生同步 Hook 入口 `native/dev-lead-hook/`（直连 `dev-lead.sock` 走 `AF_UNIX` 同步调用，50 次实测 `PreToolUse` P50 ≈ 4.7ms、P95 ≤ 6ms，彻底消除每次工具调用的 Python 冷启动；常驻服务未启动或连接失败时自动透明降级执行 `hooks/dev-lead-hook.py`）；新增 `scripts/build-native-hook.sh` 与 `./install.sh --native-hook`（并在 `.install-meta.json` 记录 `nativeHook` 状态）。
  - 升级 Sidecar 面板 `plugins/dev-lead-panel/sidecars/panel/lib/infra/kernel-client.mjs`：优先经 Node 内置 `net.createConnection` 走 UDS 调用 `dev-lead-service`，不可达时自动无缝回退原 `spawn python3 core/cli.py`。
  - 新增硬预算上下文构建器 `core/context_builder.py` 与 `python3 core/cli.py context build --lead <lead> [--budget 2500]`：按 6 段固定预算（身份 ≤200、规则 ≤400、活跃任务 ≤600、待决定/阻塞 ≤400、近期结论 ≤300、证据索引 ≤200，总计硬控 ≤2,500 Token）组装恢复上下文，超出预算时显式注明「省略了 N 条，可用 `core/cli.py ...` 分页查看」，并接入 `hooks/messages.py` 在 `state.md` 过大时自动切换预算摘要。
  - 为四端内置 Harness 插件（`antigravity`/`claude`/`codex`/`cursor`）补齐显式 `capabilities()` 能力台账（含 `supports_katex`、`supports_user_markdown`、`supports_token_count`、`supports_compact_event`、`supports_native_session_api`、`supports_pre_tool_use_matcher`、`delivery_mode`），并新增系统体检命令 `python3 core/cli.py doctor` 汇总四端能力、SQLite WAL/Schema 健康、UDS 服务运行态与插件健康度。
  - 新增结构化硬权限引擎 `core/policy.py` 与 `python3 core/cli.py policy eval`，支持外置项目个人规则 `<home>/projects/<project_id>/rules.md` 与 `<home>/machines/<host_id>/projects.json`（向后兼容仓库 `.dev-lead.md` / `.dev-lead.local.md`）；软偏好后覆盖前，硬权限按语义合并（允许取交集、禁止与人工确认取并集、限额取更严），专项规则无法突破本机设备禁区，并联动 `leases` 表拦截被其他会话/机器占用的 `device`/`worktree` 资源（已接入 `core/gate.py`）。

- **硬内核状态机、证据门禁与确定性直跑存证（Schema v4，`core/schema.py`、`core/store_runs.py`、`core/verification.py`、`core/cli.py`）**：
  - 数据库幂等升至 `SCHEMA_VERSION = 4`（仍保持 `MIN_READER_SCHEMA_VERSION = 1` 双向兼容，升级前自动热备 `dev-lead.db.bak-v3`），新增 5 张核心表：`task_runs`、`evidences`、`leases`、`decision_deliveries`、`outbox_events`；为 `tasks` 补齐 `lifecycle_state`（10 态：`captured`/`queued`/`running`/`waiting_decision`/`waiting_external`/`failed`/`awaiting_review`/`delivered`/`archived`/`cancelled`，与旧 `status` 双向同步）、`task_type`、`verification_level`、`current_run_id`、`revision`，为 `decisions` 补齐 `version` 乐观锁与 `delivery_state`。
  - 新增 `python3 core/cli.py run --lead <lead> [--task-id <id>] --kind test|runtime|check [--cwd <dir>] -- <cmd...>`：确定性直跑命令，全量日志按 SHA-256 写入 `<home>/<lead>/evidences/<sha256[:16]>.log`（0600 权限）并入库 `evidences`，stdout 仅输出紧凑 JSON（含 `evidence_id`、`exit_code`、`result`、`revision`、≤10 行摘要与 `log_path`）。
  - 新增证据验收门禁与交付凭据 `python3 core/cli.py task receipt --task-id <id> [--cwd <dir>]`：`code` 任务结单至少需要匹配当前 git 工作区指纹的 `TEST_VERIFIED`，`ui` 任务至少需要 `RUNTIME_VERIFIED`；代码改动导致 `revision` 变化时旧证据自动标为过期（`stale=True`），缺证据结单返回 `EVIDENCE_MISSING`（传 `--force` 强制放行时记录 `completion_gate_bypassed` 审计事件）。
  - 新增单调递增 `Lease(epoch)` 租约命令 `python3 core/cli.py lease acquire|renew|release|verify|list`（覆盖 `task`/`device`/`worktree`），接管递增 `epoch`，旧 `epoch` 写操作一律返回 `LEASE_EXPIRED`。
  - 新增双态决策投递与服务端 5 秒撤销窗：`decision-submit` 支持 `--request-id` 幂等键、`--expected-version` 乐观锁与 `--undo-window-ms`；新增 `core/cli.py decision-undo`、`core/cli.py delivery claim|ack|finish|retry|list` 与面板接口 `POST /api/decisions/undo`，Hook 改为租约领取（超时自动重领，不再一读即永久消费）。

### Changed

- **事务后置投影、禁止绕过终态与诚实 Watchdog（`core/schema.py`、`core/store.py`、`core/watchdog.py`、`plugins/dev-lead-panel/`）**：
  - 将 `state.md` 投影渲染与 `.rev` 原子写入统一移至 SQLite `COMMIT` 之后执行，回滚时自动丢弃，消除写锁期间的同步 `fsync` 阻塞。
  - 禁止通用 `update_task` / `task update --status done` 直接改任务为完成态，统一拦截并返回 `INVALID_STATE_TRANSITION`（须走 `task complete` / `task deliver` 通过证据门禁）。
  - `core/watchdog.py` 新增 5 态诚实健康观察字段 `healthObservation`（`observed_running`/`idle`/`unreachable`/`unknown`/`overdue`）与 `lastSeenMs`（无真实运行心跳时诚实输出 `unknown`），并校核简报 `mtime` 晚于任务/run 的 `started_at_ms`，防止同名历史残留简报误判 `ready_to_collect`。
  - 移除面板 `api-handlers.mjs` 中会吞掉 3 秒内 A→B 真实改选的进程内 5 秒 `Map` 去重，改由内核 `request_id` 幂等与 `expected_version` 乐观锁控制。

- **低阻力 `decision create --opt` 与自动 `P#` 编号分配（`core/cli.py`、`core/cli_handlers.py`、`core/store_decisions.py`）**：
  - `core/cli.py decision create`（及 `decision update`）新增可重复短参数 `--opt`，支持 `"A*: 推荐方案标题 | 可选详细说明"`、`"B: 备选方案"`、中英文冒号（`:`/`：`）、`（推荐）`/`(recommended)` 标记，以及省略前缀（`--opt "直接写文案"` / `--opt "*直接写推荐文案"`）时自动按 `A`/`B`/`C` 顺次分配 key；与 `--options-json` 互斥（同时传入返回清晰报错并退出非零），单传 `--options-json` 保持完全兼容。
  - `create_decision` 在未传 `--decision-id` 时，在同一写事务内扫描当前实例 `decisions` 表全部历史与在途记录，取 `P<正整数>` 最大值递增分配 `P{max_n + 1}`（无记录从 `P1` 起），彻底避免编号碰撞或覆盖旧记录。

### Changed

- **收窄三端 `PreToolUse` matcher 消除高频只读与 UI 工具同步冷启（`plugins/builtin/harness-{antigravity,claude,codex}/dev-lead-plugin.json`、`docs/`）**：
  - 将 Antigravity、Claude Code、Codex 的 `PreToolUse` `matcher` 从全量通配（`*` / `.*`）收窄为精确锚定正则，仅对写文件、Shell 执行与子代理派发/管理工具同步触发 `PreToolUse` Hook（Cursor `preToolUse` 无 `matcher` 字段保持不变）。
  - `read_file`、`view_file`、`grep_search`、`list_dir`、`find_by_name`、`update_focus`、`update_steps`、`search_web`、`ask_question`、`Read`、`Grep`、`Glob`、`LS` 等高频无状态只读与 UI 工具实现零同步 Python 冷启开销；`core/gate.py` 全部 4 条硬红线及安全闸门内核逻辑完整保留。
- **显性 `P#` 拍板契约写入 Skill 与 SSOT（`skills/dev-lead/SKILL.md`、`hooks/dev-lead-hook.py`、`README.md`、`docs/manual/`）**：
  - `SKILL.md` SSOT 第 5 条与正文第 3 节第 2 条、`dev-lead-hook.py` `FALLBACK_RECOVERY_RULES` 同步明确：严禁在普通解答或异步汇报末尾顺嘴夹带二选一；必须先调 `core/cli.py decision create` 落盘拿到真实 `P#` 编号再在回复中带 `P#` 列出选项，没带 `P#` 即视为漏记违规；收到 `[拍板 ...]` 时精准执行并 `decision resolve`。
- **主对话直做与子代理委派分流规则升级（`skills/dev-lead/SKILL.md`、`hooks/dev-lead-hook.py`、`README.md`、`docs/manual/`）**：
  - 将原「查证据和工程操作全部委托子代理（无论命令多短）」调整为按上下文噪音与耗时分流：已有结论、状态查询（分支/`HEAD`/工作区/代理在线/本地配置）及点状低噪音极轻操作（已知精确路径 1–2 个小文件速查、输出极短的单条 CLI 如 `git pull`/`sync now`/`plugin doctor`、更新状态或改配置几行）由主对话直接完成。
  - 高噪音读取（跨文件检索、全仓摸底、翻大段日志、看视频、根因深挖）、耗时刷屏操作（构建、全量测试、打包、模拟器操控与录屏）、正式写码与多任务并行，以及独立代码审查与验收复核继续委托子代理，仍遵守双文件交付协议（详报 `reports/<id>.md` + ≤ 8 行简报 `reports/<id>.summary.md`，仅回传简报）。

### Added

- **四维正交规则分层与实例专属角色规则（Schema v3，`core/layers.py`、`hooks/layer_sync.py`）**：
  - 支持 **L1 全局共享（`preferences.md`）→ L2 本机私有（`local.md`，永不云同步）→ L3 仓库规则（`.dev-lead.md` 共享 + `.dev-lead.local.md` 个人）→ L4 实例专属规则（`instances.rules_md`）** 四层规则加载与按行安全截断（可通过 `DEV_LEAD_MAX_LAYER_CHARS` 调整上限）。
  - 纯文件系统解析 `.git` 与 `commondir`（零 `git` 子进程），在 git worktree 下自动回溯继承主仓 `.dev-lead.local.md` 并允许子 worktree 局部覆写；`.gitignore` 与 `scripts/check-standards.py --staged` 拦截 `.dev-lead.local.md` 防止误提交。
  - SQLite 幂等升级至 Schema v3（`SCHEMA_VERSION = 3`、`MIN_READER_SCHEMA_VERSION = 1`），升级前经 `conn.backup()` 生成 `0600` 热备 `dev-lead.db.bak-v2` 并为 `instances` 增加 `rules_md` 列；新增 `core/cli.py instance upsert --rules / --rules-file`（支持 `-` 读 stdin），自动投影至只读 `state.md` 的 `## 专属角色与规则` 区块并在总览快照返回 `hasRules`。
  - Hook 恢复锚点在 `state.md` 已含 `## 专属角色与规则` 时不重复贴出 `rules_md`，普通轮次按 4 个独立指纹键增量同步（无变更零注入，改单层只推该层，跨仓切换 `cwd` 自动刷新仓库层）。
  - `PreToolUse` Gate 3 放行 `local.md`；`builtin.protected-device-guard` 优先读取 `local.md` 并叠加 `preferences.md`；回复风格与面板自动更新策略遵循 `ENV > local.md > preferences.md`，面板 `rev-watcher.mjs` 同步监听 `local.md`。
  - `sync.v1` 双向兼容同步 `instances.rules_md`：收到缺少 `rules_md` 键的旧版远端快照时保留本机规则防误擦，`local.md` 与 `.dev-lead.local.md` 绝不进入云同步快照。
  - 新增架构决策记录 [ADR-0006](./docs/adr/0006-four-layer-rules-and-instance-roles.md)。

## [0.0.1] - 2026-12-25

> 正式发版前的敏捷开发阶段基线版本，全仓版本号统一固定为 `0.0.1`。

### Added

- **SQLite WAL 微内核与单向只读投影（`core/`）**：
  - 使用 Python 3.12 标准库 `sqlite3`（WAL 模式 + `busy_timeout` + `0600` 权限）集中管理 7 张核心表（`instances`、`tasks`、`decisions`、`inbox`、`events`、`session_bindings`、`meta_kv`）与 4 张隔离插件表（`plugins`、`plugin_kv`、`plugin_ui_state`、`plugin_cursors`）。
  - 每次经 `core/cli.py` 或 Hook 写库提交后，自动原子生成带 `<!-- dev-lead:projection:readonly -->` 标记的只读 `<name>/state.md` 并推进单文件变更信号 `.rev`；`preferences.md` 与 `reports/*.md` 继续保留为纯 Markdown。
  - 提供 `python3 core/cli.py` 统一内核读写入口（`instance`、`task`、`decision`、`intake`、`handoff`、`dispatch`、`inbox-drain`、`events`、`gate`、`decisions-snapshot`、`overview-snapshot`、`decision-submit`、`decision-snooze`、`pending-ack-clear`、`plugin`、`sync`、`x`），硬锁定 17 个核心保留命令禁止插件覆写。
- **`PreToolUse` 四类内核硬闸门、活跃防撞单与 5 态 Watchdog**：
  - `core/gate.py` 永远最先校验 `owner_mismatch`、`readonly_projection`、`cross_lead_boundary` 与 `ext_ref_collision` 四条硬红线，任何插件无权改判 `ALLOW`。
  - 数据库部分唯一索引 `UNIQUE(ext_ref) WHERE status = 'active'` 配合 `intake` 与 `handoff` 事务防撞单；`core/watchdog.py` 统一输出 `active`、`ready_to_collect`、`stalled`、`blocked`（支持 `after:T#` 依赖）与 `next_ready` 5 态健康评估。
- **三层微内核插件体系与 12 个内置插件（`core/plugins/`、`plugins/builtin/`、`plugins/examples/`）**：
  - 支持 `plugins/builtin/` → `$DEV_LEAD_HOME/plugins/` → `<workspace>/.dev-lead/plugins/` 三层发现，保护 `builtin.*` 禁外部覆写，工作区可执行插件默认 `untrusted` 须经 `plugin trust` 锁 SHA-256 指纹。
  - 支持 `declarative`（< 2ms）、`inproc_python`（只读门面零裸连接）与 `subprocess_stdio`（环境变量白名单清洗与 stdout 上限）三态执行、单事务声明式 `effects` 原子落盘、分级熔断（`fail_open` 3 次熔断，`fail_closed` 永不自动熔断放行）与游标异步事件泵（`.pump.lock` 短命子进程）。
  - 内置 12 个插件：4 个客户端 Harness 插件（`harness-antigravity`、`harness-claude`、`harness-codex`、`harness-cursor`）、3 个云端状态同步插件（`sync-github`、`sync-s3`、`sync-webdav`）、2 个安全闸门插件（`git-safety-gate`、`protected-device-guard`）、3 个业务集成插件（`github-intake`、`webhook-notifier`、`repo-health-patrol`），并附私有插件示范模板 `plugins/examples/local-daily-brief/`。
- **多机云端状态同步内核与离线导入导出（`core/sync*.py`、`sync.v1`）**：
  - 默认纯本地零网络；便携快照信封 `Envelope v1`（`contentSha256` 校验与 `minReaderEnvelopeVersion` 前向守卫）自动剥离本机路径、会话归属与插件运行态；写库前经 `conn.backup()` 生成 `0600` 滚动热备 `dev-lead.db.bak-pre-sync`。
  - 支持 90 天删除墓碑防复活、并发 `ext_ref` 确定性去重、`preferences.md` 三方比较冲突备份（`preferences.conflict-<ts>.md`）、CAS 冲突重试、`sync configure` 敏感键硬拦截、以及 `sync export/import` 离线快照迁移。
- **极薄 Node Sidecar 网关与 4 槽位受控 SDUI 决策工作台（`plugins/dev-lead-panel/`）**：
  - 零 npm 依赖，后端通过 `kernel-client.mjs` 调用 `core/cli.py`、通过 `rev-watcher.mjs` 仅监听 `.rev` 与 `preferences.md` 推送 SSE、通过 `transport.mjs` 按清单规格声明式投递；支持独立浏览器启动器 `./scripts/dev-lead-panel.sh --open` 与安全快进更新 `./update.sh`。
  - 前端拆为模块化原生 ESM 与双主题 CSS，支持宽屏三栏/中宽双栏/窄侧栏联动、Quick Look 证据预览（HTTP `Range 206` 与 SVG `sandbox` CSP）、一键「直接发」与 5 秒真撤销、在途总览与 4 槽位受控 SDUI（6 种 v1 原语、未知 `kind` 纯文本降级、白名单动作 `POST /api/plugins/:id/action`）。
- **工程门禁与双页静态官网（`scripts/`、`.githooks/`、`.github/workflows/`）**：
  - `scripts/check-standards.py` 零依赖校验提交格式、分支名、四处版本强一致（`core/utils.py`、`plugin.json`、`package.json`、`server.mjs`）及插件 `minKernelVersion`、`SKILL.md`↔Hook SSOT、暂存卫生、全仓源码 ≤ 500 行（零豁免）与插件清单规范。
  - `scripts/build-site.py` 零依赖编译双页官网（`index.html` 与 6 章说明书阅读器 `docs.html`）。
