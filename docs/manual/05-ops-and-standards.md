# 四维规则分层、环境变量、私有插件与工程规范

> 掌握四维正交规则分层（全局 `preferences.md` / 本机 `local.md` / 仓库 `.dev-lead*.md` / 实例 `rules_md`）、完整环境变量与云端状态同步凭据/配置键对照表、多端回复风格自动降级、安全快进自动更新护栏、从示范模板开发私有插件（`plugins/examples/local-daily-brief/`），以及 `dev-lead` 仓库自身的零外部依赖、零豁免工程纪律。

## 四维正交规则分层与环境变量

`dev-lead` 把规则按生效范围与同步边界拆为四层，**后层覆盖前层**，每层按行安全截断（可通过 `DEV_LEAD_MAX_LAYER_CHARS` 调整预算）。压缩或换窗恢复（硬控 `≤ 2,500 Token`）时，`core/context_builder.py` 会保底置顶 `instances.rules_md`（`## 专属角色与规则`），避免预算收紧时把实例专属规则裁掉；Hook 恢复锚点在 `state.md` 已含 `## 专属角色与规则` 时不重复贴出实例规则；普通轮次按 4 个独立指纹键增量同步，无变化零输出、改单层只推该层、跨仓切换目录自动刷新仓库层：

| 层级 | 位置 | 同步与安全边界 | 典型用途 |
|---|---|---|---|
| **L1 全局共享** | `~/.local/share/dev-lead/preferences.md` | 参与 `sync.v1` 云同步 | 跨机器、跨项目的沟通口径、默认回复风格、通用红线 |
| **L2 本机私有** | `~/.local/share/dev-lead/local.md` | **永不云同步**；Gate 3 显式放行；面板 `rev-watcher` 实时监听 | 本机受保护设备 UDID / SSH 主机、本地路径、本机回复风格与自动更新覆写 |
| **L3 仓库规则** | `<repo>/.dev-lead.md`（共享）+ `.dev-lead.local.md`（个人） | `.dev-lead.local.md` **永不云同步**，已加 `.gitignore` 且受 `check-standards.py --staged` 拦截 | 项目构建/验收约定与个人仓库习惯；git worktree 零子进程自动继承主仓 `.dev-lead.local.md` 并支持子 worktree 局部覆写 |
| **L4 实例专属** | SQLite `instances.rules_md`（投影至 `<lead>/state.md` `## 专属角色与规则`） | 随实例参与 `sync.v1` 双向兼容同步（旧版快照缺键不误擦本机规则） | 单大管家专属人设、审查视角或专项流程，通过 `core/cli.py instance upsert --name <lead> --rules "..."` 或 `--rules-file <path\|->` 维护 |

> **外置项目规则与硬权限语义合并（`core/policy.py`）**：除仓库内 `.dev-lead.md` / `.dev-lead.local.md` 外，也支持将个人项目规则外置到 `~/.local/share/dev-lead/projects/<project_id>/rules.md`，并通过 `~/.local/share/dev-lead/machines/<host_id>/projects.json` 按本机路径映射 `project_id`。策略引擎严格区分**软偏好**（后层覆盖前层，如回复风格）与**硬权限**（允许集合取交集、禁止与需人工拍板集合取并集、限额取最小值）——项目或实例专项规则永远无法放宽本机 `local.md` 的设备禁区或操作封禁，同时联动 `leases` 表拦截已被其他会话/机器占用的 `device` 与 `worktree`。可用 `python3 core/cli.py policy eval --action <action> --lead <lead>` 随时验证生效结果。

### `preferences.md` 与 `local.md` 可配项

首次启动任一大管家实例时，Hook 会自动在 `~/.local/share/dev-lead/preferences.md` 生成全局偏好模板。你可以随时用任意编辑器修改 `preferences.md` 或新建本机私有的 `local.md`——保存后，活跃大管家在下一轮 Hook 触发时会自动发现变更并推送对应层增量同步，同时面板也会即时感知。若已配置云端状态同步，`preferences.md` 会按上次同步基线 SHA-256 做三方合并（冲突时全文备份至 `preferences.conflict-<timestamp_ms>.md`），而 `local.md` 始终只留在本机。

可配置的核心项包括：

```markdown
# Dev Lead 全局偏好与红线

## 沟通与工作风格
- 回复风格：cat-latex
- 自动更新：notify
- 用产品和用户视角的简明人话汇报，不贴大段代码，不造黑话。
- 常识性工程决策直接拍板，仅在产品/架构分叉处给 2–3 个选项与推荐。
- 常规进度静默，出现异常、需要拍板或完成交付时一次性汇报。

## 受保护设备与红线
- 严禁未经同意触碰受保护测试机与真机（例如 pixel-8-prod、10.0.0.88）。
- 严禁虚报运行态验证；涉及界面/交互改动必须有真实运行证据。
```

- `回复风格：`（也识别 `reply_style:`）：可选 `cat-latex`、`cat-plain`、`minimal`（优先级 `DEV_LEAD_STYLE > local.md > preferences.md`）。
- `自动更新：`（也识别 `auto_update:` / `auto-update:`）：可选 `notify`、`auto`、`off`（优先级 `DEV_LEAD_AUTO_UPDATE > local.md > preferences.md > notify`）。
- `## 受保护设备与红线` 下列出的设备标识与主机地址，会在启用 `builtin.protected-device-guard` 插件后直接成为 `PreToolUse` 运行时 `fail_closed` 硬拦截名单（建议把本机设备 UDID 写在 `local.md`，插件会优先读取 `local.md` 并叠加 `preferences.md`）。
- **单实例专属前缀与专属角色规则**：可通过 `python3 core/cli.py instance upsert --name <实例> --header "..."` 配置专属前缀，或通过 `--rules "..."` / `--rules-file <path|->` 写入该实例的专属角色与审查规则（自动投影到只读 `state.md` 的 `## 专属角色与规则`）。

### 环境变量覆写清单

环境变量均属于可选覆写，优先级高于 `local.md` 与 `preferences.md` 中的同名设置：

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `DEV_LEAD_HOME` | `~/.local/share/dev-lead` | 自定义状态数据与用户私有插件根目录 |
| `DEV_LEAD_STYLE` | `local.md` → `preferences.md` | 强制覆写回复风格（`cat-latex` / `cat-plain` / `minimal`） |
| `DEV_LEAD_TOKEN_WARN` | `150000` | 单周期上下文 Token 轻提醒阈值，达到时提醒 `/compact`（设为 `0` 可关闭全部水位提醒） |
| `DEV_LEAD_TOKEN_HANDOFF` | `250000` | 高水位强提醒阈值，达到后同时向用户与模型注入 `/compact` / `handoff` 换班建议，之后每增 100k 补提一次 |
| `DEV_LEAD_TURN_GUARD` | `soft` | 主对话纯内存回合预算与首轮重活提醒模式：`soft`（默认仅软提示）、`hard`（达上限硬拦并引导派发子代理）、`off`（关闭） |
| `DEV_LEAD_NO_RELOAD_SIDECAR` | `0` | 设为 `1` 时跳过 `./install.sh` 收尾的面板 Sidecar 安全热重载（等价 `--no-reload-sidecar`） |
| `DEV_LEAD_STALL_MINUTES` | `25` | Watchdog 与 Hook 判定在途任务「疑似停滞」的分钟阈值 |
| `DEV_LEAD_AUTO_UPDATE` | `local.md` → `preferences.md`（默认 `notify`） | 覆写自动更新模式（`notify` / `auto` / `off`） |
| `DEV_LEAD_MAX_LAYER_CHARS` | 4000 / 6000（按层） | 覆写单层规则注入的按行安全截断字符上限 |
| `DEV_LEAD_UPDATE_BRANCH` | `main` / `master` | 覆写允许执行自动快进更新的受控分支名 |
| `DEV_LEAD_UPDATE_REMOTE` | `origin` | `./update.sh` 检查和拉取的 Git Remote 名称 |
| `DEV_LEAD_SUPERVISED` | 自动检测宿主环境 | 显式控制面板更新后是否允许托管优雅重启（独立模式默认 `0` 禁自退出） |
| `DEV_LEAD_HARNESS` | `auto` | `./install.sh` 默认安装的 Harness 列表 |
| `DEV_LEAD_PANEL_PORT` / `ANTIGRAVITY_SIDECAR_WEB_PORT` | `0`（随机空闲端口） | 决策面板服务监听的 `127.0.0.1` 端口 |
| `ANTIGRAVITY_CONFIG_DIR` | `~/.gemini/config` | 自定义 Antigravity 全局配置目录 |
| `DEV_LEAD_SKILL_DIR` | `~/.agents/skills/dev-lead` | 自定义主规范 Skill 软链路径 |
| `DEV_LEAD_INBOX_FALLBACK` | `1`（默认开启） | Antigravity `agentapi` 不可用时自动降级写入 SQLite `inbox`；设 `0` 可关闭降级 |
| `DEV_LEAD_CLAUDE_CLI_DISPATCH` / `DEV_LEAD_CLAUDE_BIN` / `DEV_LEAD_CLAUDE_WAKEUP_ARGS` | `0` / `claude` / 空 | 设为 `1` 时，写入 SQLite `inbox` 后以非阻塞方式唤醒 `claude --resume <id> -p ...`（可追加自定义唤醒参数） |
| `DEV_LEAD_CODEX_CLI_DISPATCH` / `DEV_LEAD_CODEX_BIN` / `DEV_LEAD_CODEX_WAKEUP_ARGS` | `0` / `codex` / 空 | 设为 `1` 时，写入 SQLite `inbox` 后以非阻塞方式唤醒 `codex exec resume --skip-git-repo-check --dangerously-bypass-hook-trust <id> ...` |
| `DEV_LEAD_DISABLE_ASYNC_PUMP` | `0` | 设为 `1` 时关闭 `append_event` 提交后自动拉起的短命异步事件泵 |
| `DEV_LEAD_WEBHOOK_URL` / `DEV_LEAD_WEBHOOK_KIND` / `DEV_LEAD_WEBHOOK_SECRET` | 无 / `auto` / 无 | `builtin.webhook-notifier` 通知目标地址、通道类型（`feishu`/`slack`/`generic`）与签名密钥 |
| `WB_WECOM_CONFIG_DIR` / `DEV_LEAD_WECOM_CONFIG` / `DEV_LEAD_WECOM_IPC_URL` / `DEV_LEAD_WECOM_NOTIFY` | `~/.config/workbuddy-app-tools` / 空 / `wecom.json` / 开启 | `builtin.wecom-notifier` 企微配置目录/文件路径覆写、回环 IPC 地址覆写，以及设为 `0` 关闭推送 |
| `DEV_LEAD_GITHUB_REPOS` / `DEV_LEAD_STALE_PR_HOURS` / `DEV_LEAD_GH_BIN` | 无 / `24` / `gh` | `builtin.github-intake` 同步目标仓库、滞留 PR 小时阈值与 `gh` 可执行路径 |
| `DEV_LEAD_PATROL_REPO` | 当前工作区 | `builtin.repo-health-patrol` 巡检的目标仓库路径 |

### 通信中心（Message Center）、3-Socket 隔离与 `channel.v1` 双向企微

`dev-lead` 将跨客户端消息投递、跨管家协同与多 IM 通道统一收敛到 **Message Center（自 Schema v6 引入，当前 Schema v8）**，彻底移除早期寄生在面板 Sidecar 中的过渡企微桥接与猜测式对话抓取，让四端执行器处于平等地位，且无需把任何外部通道密钥写入 `dev-lead` 数据库：

- **Center 驻留 `dev-lead-service` 与 3-Socket 隔离**：
  - `dev-lead.sock`：继续专职 Hook、`PreToolUse` 硬闸门、CLI 与短期查询 RPC，保障热路径低延迟；
  - `dev-lead-runtime.sock`：由独立后台线程单 `asyncio` 事件循环托管，负责各端 `RuntimeDriver` 反向注册、会话表上报、心跳与双向 `runtime.invoke` / `runtime.inspect`；
  - `dev-lead-channel.sock`：同属独立 `asyncio` 监听器，接收鉴权后的外部 Channel Gateway 入站事件；
  - 双新 UDS 均强制 `0600` 权限、OS 同 UID 校验（macOS `LOCAL_PEERCRED` / Linux `SO_PEERCRED`）与 1 MiB 单帧上限；SQLite 幂等升至 Schema v6（新增 8 张 `mc_*` 表与 `session_bindings` 扩展列，升级前自动热备 `dev-lead.db.bak-v5`）。
- **M:N 通道绑定与防环治理**：
  - 同一外部通道或多账号可按需绑定到多个大管家，入站路由严格遵循 **专属机器人 > 线程粘性 > `@管家名` 前缀 > 通道默认路由**；出现冲突或无匹配绑定时直接 Fail-Closed 返回 `AMBIGUOUS_ROUTE` / `NO_ROUTE`，不做隐式全局兜底；
  - 内置 **5 层 Echo Loop 防护**（含 `UNIQUE(source_namespace, idempotency_key)` 严格去重与出站 `provider_message_id` 回声拦截）；跨管家委派受 `rootId` 因果链预算（默认最大跳数 4、32 条消息、12 次执行、同组合 10 条/分钟）、有向环拦截以及 `reply_expected` / `no_reply` 策略约束。
- **平等四端 `RuntimeDriver` 与 Antigravity 反向注册 Host Driver**：
  - `runtime/drivers/`（接口与注册表）与 `plugins/harnesses/runtime_drivers.py`（通过 `plugins/extensions/harnesses/` 注册）统一调度四端驱动，多窗口按 `runtime_id + session_id` 精确选路、互不覆盖：
    - **Antigravity（`AntigravityRemoteDriver`）**：通过 `dev-lead-runtime.sock` 调度宿主端极薄 `HostDriver` 反向探针（`plugins/dev-lead-panel/sidecars/panel/lib/host/`）。探针仅在本地读取并隔离 `ANTIGRAVITY_LS_ADDRESS` 与 `ANTIGRAVITY_CSRF_TOKEN`（全链路脱敏且绝不经 UDS 外传），响应 `runtime.invoke` 调用 `agentapi`、响应 `runtime.inspect` 调用 `ConversationService` 并定期上报多窗口会话表；
    - **Claude Code（`ClaudeCLIDriver`）**：通过 `claude --resume <sessionId> -p <prompt>` 唤醒目标会话执行；
    - **Codex（`CodexCLIDriver`）**：通过 `codex exec resume <sessionId> <prompt>` 唤醒目标会话执行；
    - **Cursor（`CursorHookDriver`）**：声明 `activeWake=False`、`passiveReceive=True`、`explicitReply=True`，经被动队列与 Hook 注入接收消息，再由显式 MCP 工具回传结果；
  - 目标离线时投递保持 `queued` 且不消耗重试预算；提交前先持久化 `submitted`，结果不确定时显式入 `unknown` 待 `reconcile_stale` 核对恢复，配合 `claim_epoch` 乐观锁防并发重复执行。
- **MCP 确定归因与 `comm` CLI 运维命令**：
  - 回复归因统一走带可信 `ActorContext` 的 MCP 工具（`devlead_message_send`、`devlead_message_reply`、`devlead_message_status`、`devlead_channel_bind`、`devlead_channel_list`）：严禁调用方自报 `from_lead` 或跨会话冒名提交，`devlead_message_reply` 自动沿原请求保存的 `reply_route_json` 精准回路由并强制一次性终态写入；
  - 日常排查与绑定维护可通过 `python3 core/cli.py comm ...` 查看通道/绑定与在线 `RuntimeDriver`、维护 M:N 绑定、查询或发送消息，以及对 `unknown`/滞留投递执行核对。
- **ChannelPort v1.1 纯 7 字段入站、独立 `card_action` 与 `builtin.wecom-notifier`**：
  - **纯 7 字段入站（`POST /v1/channels/<channel_id>/inbound` / `POST /v1/channels/wecom/inbound` 与 `dev-lead-channel.sock`）与渠道自管 Owner**：启用 HTTP Bridge 后在 `127.0.0.1:0` 监听并原子写入 `0600` 权限 `~/.local/share/dev-lead/wecom-bridge.json`（含独立随机 Bearer Token，退出时校验 `pid + token` 后才删除防误删）。HTTP 与 `channel.sock` 统一只接受纯净 7 字段 `ChannelPort v1.1` 载荷（`chat_id`、`chat_type` 仅 `direct`/`group`、`message_id`、`sender_id`、`mentioned` 严格布尔、`content` 对象，以及可选 `reply_to` 对象；严禁 `meta`，非合法 7 字段直接返回 `422 INVALID_ARGS`），交互卡片回调走独立 `POST /v1/channels/<channel_id>/card_action`（不发流式占位帧）。发送者 `is_owner` 身份完全由 `owner_resolver.resolve_channel_owner` 经 `mc_owners` 与渠道适配器 `channel.list_owners`/`channel.get_user`（TTL 缓存）Fail-Closed 权威裁定，绝不采信入站载荷中的 `is_owner` 字段；群名与发信人展示名由 `mc_chats`/`mc_users` 目录缓存及 `python3 core/cli.py comm bind --channel wecom --lead <实例> --conversation-id <chatid> --label "<群备注>"` 维护；
  - **白名单群免 `@` 旁听消息（`mentioned: false`）**：7 字段载荷中 `mentioned: false` 自动归类为 `trigger=passive_watch`、`is_mention=false`，跳过正文 `@prefix` 解析（防止群友互 `@` 触发 `NO_ROUTE` 或误跳其他管家），Prompt 自动附 `[旁听消息 · 未@机器人，默认静默记录，仅需介入时再回复]` 与 `trigger=passive_watch is_mention=false`（群名与发信人昵称经目录缓存清洗后注入）；目标管家静默不回转 `idle` 超过 `idle_grace_ms` 后 `reconcile_stale()` 按 `completed` 正常完结（绝不误报 `INVOCATION_ORPHANED`），同时保留 `reply_expected` 与 `replyToken` 以便确需介入时直接回原群；
  - **双向出站与异步通知（`builtin.wecom-notifier` v1.1.0）**：完整保留原 `notifier.deliver`（订阅 `decision_created` / `task_completed` / `task_stalled` / `patrol_alert`，缺失配置礼貌返回 `skipped` 不触发熔断）与面板「在途总览」`wecom-notifier-health` 状态卡及 `test_ping`，同时新增 `channel.describe` 与 Fail-Closed 的 `channel.deliver`；运行时按需读取 `~/.config/workbuddy-app-tools/wecom.json`，仅放行回环地址（`127.0.0.1`、`localhost`、`::1`），使用标准库 `urllib.request.ProxyHandler({})` 绕过系统代理直连 `/v1/send/report`（`format: "markdown"`），`channel.deliver` 会把群聊或单聊 `destination` 透传为 `chatid`（发回原群或原会话，`destination` 为空时省略 `chatid` 回落 `owner_userid`；`notifier.deliver` 不受影响），自动清洗 KaTeX 并按 UTF-8 字节安全截断至 ≤ 4000 字节，全路径异常文案自动脱敏抹除 `ipc_token`。

### 跨会话召回、回合预算守卫、记忆墓碑与 Sidecar / LaunchAgent 自愈（Schema v7–v8）

Schema v7–v8 在保持零外部依赖与零内置模型调用的前提下，把高频运维、任务清晰展示与上下文治理能力按四层架构清晰落位（DDL 位于 `core/schema.py` 与 `core/schema_extensions.py`，升级前自动热备 `dev-lead.db.bak-v<old>`）：

- **记忆墓碑与写前守卫（`core/memory_guard.py`）**：写库前执行 Fail-Closed 校验，涵盖遗忘墓碑防火墙（`memory_tombstones`，阻断已拒绝或已遗忘条目按内容哈希或 `source_ref` 复活）、单条 240 Token 上限、敏感凭据检测拒录以及重复/矛盾提示；CLI 同步扩展 `runtime/cli.py memory forget|audit`；Hook 在 `PreTurn` 仅于明确用户纠偏/红线信号命中时附 1 行轻量候选建议（严格 Fail-Open）。
- **零模型跨会话转录检索与召回预检（`plugins/extensions/recall/transcript_search.py`）**：绑定会话收到新用户输入时，Hook 以 ≤15 ms 时间预算增量同步当前 `transcript_path`（过滤工具大输出与 base64），通过实体优先遮罩抽词与稀缺度过滤（≤5/≤2 会话，自动排除当前会话防自匹配）执行 `precheck_recall()`，命中后 Fail-Open 注入 ≤400 Token `[dev-lead 历史线索]` 指针（截断片段必附 `(原文 N 字)` 防幻觉），并配套 MCP 工具 `devlead_transcript_search` / `devlead_transcript_read` 两段式按需读取原文。
- **纯内存回合预算与首轮重活提醒（`plugins/extensions/recall/turn_guard.py`、`core/gate.py`、`runtime/service.py`）**：`dev-lead-service` 托管单例有界 LRU `TurnBudgetTracker` 并开放 `turn_guard_reset` / `turn_guard_status` RPC；`PreToolUse` 在全部核心硬闸门、插件门禁与策略放行后以 <0.1 ms、零 DB 写锁运行检查，默认 `soft` 模式只返软提示，设 `DEV_LEAD_TURN_GUARD=hard` 可在达到上限时硬拦并引导派发子代理。
- **任务显式小标题与统一任务总览（Schema v8，`core/task_titles.py`、`runtime/snapshots.py`）**：为 `tasks` 新增可选列 `short_title`，面板在途总览整合为单一任务状态清单（`待确认`/`处理中`/`未处理`/`失败`/`已完成`/`已取消`），并把 `reports/*.summary.md` 结构化挂载回所属任务。
- **`./install.sh` 面板 Sidecar 安全热重载与旧 macOS `launchd` plist 自愈**：
  - 安装或刷新收尾时，`reload_panel_sidecar()` 仅对命令为 `Antigravity Helper` / `node server.mjs` 且 `lsof -a -p <pid> -d cwd` 精确匹配面板目录的进程发送 `SIGTERM`，借 Antigravity `restart_policy: always` 自动拉起新探针代码（可传 `--no-reload-sidecar` 或设 `DEV_LEAD_NO_RELOAD_SIDECAR=1` 跳过）；
  - `install.sh` 与 `scripts/dev-lead-service.sh start|restart` 检测到 `~/Library/LaunchAgents/com.dev-lead.service.plist` 仍指向旧入口 `core.service` 时，自动调用 `./scripts/dev-lead-service.sh install-launchd --load` 原地升级到 `hooks.service_runner`，保证老用户升级后常驻服务平滑重启。

### 云端状态同步环境变量与配置键对照表（`sync.v1` 多机同步与离线迁移）

云同步后端严格贯彻**凭据绝不落盘**铁律：`sync configure` 会直接拒绝包含 `token`、`secret`、`password`、`passwd`、`pwd`、`accessKey`/`access_key`、`secretKey`/`secret_key`、`apiKey`、`privateKey`、`authHeader`、`authorization`、`credential`、`bearer`、`cookie` 的配置键，所有凭据统一通过环境变量传入（三插件均额外透传代理变量 `HTTP_PROXY`、`HTTPS_PROXY`、`NO_PROXY`）：

| 后端插件 / ID | 非敏感配置键（`sync configure --set`） | 鉴权环境变量与读取优先级 |
|---|---|---|
| `builtin.sync-github`（`github`） | `repo`（必填，`owner/repo`）、`branch`（默认 `main`）、`path`（默认 `dev-lead/state.v1.json`）、`apiBaseUrl`（默认 `https://api.github.com`）、`authMode`（`auto`/`token`/`gh`，默认 `auto`）、`allowInsecureHttp`（默认 `false`） | `DEV_LEAD_SYNC_GITHUB_TOKEN` → `GITHUB_TOKEN` → `GH_TOKEN`；未设且 `authMode=auto` 或 `gh` 时调用本机 `gh` CLI（支持 `GH_HOST`、`GH_CONFIG_DIR`、`DEV_LEAD_GH_BIN`） |
| `builtin.sync-s3`（`s3`） | `bucket`（必填）、`key`（默认 `dev-lead/state.v1.json`）、`region`（默认 `us-east-1`，R2 填 `auto`）、`endpoint`（留空连 AWS S3）、`pathStyle`（自定义 `endpoint` 下默认 `true`，OSS 等可显式设 `false`）、`allowInsecureHttp`（默认 `false`） | Access Key：`DEV_LEAD_SYNC_S3_ACCESS_KEY_ID` → `AWS_ACCESS_KEY_ID`；Secret Key：`DEV_LEAD_SYNC_S3_SECRET_ACCESS_KEY` → `AWS_SECRET_ACCESS_KEY`；可选 STS 临时令牌：`DEV_LEAD_SYNC_S3_SESSION_TOKEN` → `AWS_SESSION_TOKEN` |
| `builtin.sync-webdav`（`webdav`） | `baseUrl`（必填，如 `https://dav.jianguoyun.com/dav/dev-lead`）、`path`（默认 `state.v1.json`）、`username`（可选非敏感登录名）、`allowInsecureHttp`（默认 `false`） | Bearer 模式（优先）：`DEV_LEAD_SYNC_WEBDAV_TOKEN`；Basic 模式：`DEV_LEAD_SYNC_WEBDAV_PASSWORD`（必填）+ `DEV_LEAD_SYNC_WEBDAV_USERNAME`（回退配置 `username`） |

> `subprocess_stdio` 插件执行时会强制清洗环境变量：只透传安全基础变量、`DEV_LEAD_HOME` 以及插件清单中声明且已批准的 `permissions.env`，始终剥离 `ANTIGRAVITY_SIDECAR_UI_TOKEN` 与未申报密钥；云同步插件上限为 4 MiB（`MAX_SYNC_STDOUT_BYTES`），单次 HTTP 超时 15s、子进程超时 20s。

## 三种回复风格预设、多端自动降级与 KaTeX 防炸铁律

### 三种风格对比

| 预设名 | 适用场景 | 呈现样式 |
|---|---|---|
| **`cat-latex`** | Antigravity 默认 | 居中 KaTeX 彩色时间条 + `> 🐱：` 彩色随口猫语（3–20 字，贴合语境，禁鸡汤与套话） |
| **`cat-plain`** | 纯 Markdown 客户端默认降级目标 | `--- \`MM-DD HH:MM\` ---` + `> 🐱：随口猫语` |
| **`minimal`** | 偏好极简专业输出时 | 无猫语、无 LaTeX 装饰，直接干净正文（按需在首行保留简洁时间标识） |

### 多端自动降级机制

Claude Code、Codex 与 Cursor 终端/界面不支持 KaTeX `\color` 渲染与 Antigravity 特有的 `user_markdown` 卡片。各客户端插件（`plugins/builtin/harness-*/`）在代码中声明自身能力标记，非 Antigravity 客户端会自动完成两项降级，无需手动修改配置：

1. 将 `cat-latex` 自动降级为纯 Markdown 的 `cat-plain`（同时将残余 KaTeX `\color{...}{\text{...}}` 剥离为纯文本再注入）；
2. 将上下文水位提醒从 `user_markdown` 卡片改为各端原生的 `additionalContext` / `additional_context` 文本注入。

如果你希望在所有客户端都保持无猫语的极简输出，只需在 `preferences.md` 中写 `回复风格：minimal`（或设置 `DEV_LEAD_STYLE=minimal`）。

### KaTeX 猫语防炸铁律（`cat-latex` 专用）

使用 `cat-latex` 风格时，为了避免 KaTeX 渲染报错露出原始公式源码，必须严格遵守：

- 公式内**严禁**写反引号 `` ` ``，也严禁裸写 `%`、`#`、`$`、`{`、`}`、`_`；
- 英文词或技术标识直接裸写，或用中文直角引号「」包裹；
- 实在无法避开时，必须显式转义为 `\%`、`\#`、`\_`。

## 自动更新机制（`./update.sh` 与面板热更新桥接）

每次运行 `./install.sh` 都会把仓库路径、已选 Harness、是否 `--link-plugin` / `--all-clients` 以及当前版本号与 Commit 原子写入 `~/.local/share/dev-lead/.install-meta.json`（`0600`），作为更新器的运行依据。

### 三种更新模式

优先级为 `DEV_LEAD_AUTO_UPDATE` > `local.md` > `preferences.md` 中的 `自动更新：` > 默认 `notify`：

- **`notify`（默认）**：后台按 **12 小时节流**（缓存于 `.update-check.json`）静默巡检远程分支与本地插件副本漂移；发现更新时，在决策面板左上角菜单点亮红点并置顶「**发现新版本 · 一键更新**」（或「**本地代码已更新 · 同步插件**」），由你决定何时更新。
- **`auto`**：在全部安全护栏均满足且面板当前空闲（无活跃非 SSE HTTP 请求）时，自动执行快进拉取、按原安装选项重跑 `./install.sh` 同步插件；在 Sidecar 托管模式下自动优雅热重启，在独立浏览器模式下绝不自杀停服。
- **`off`**：完全关闭后台自动检查与推送提醒，仍可随时在终端手动运行 `./update.sh`。

### 四重安全护栏与升级后自动插件同步

面板 `updater-bridge.mjs` 直接调用根目录 `./update.sh --json`，确保命令行与面板共享同一套安全护栏、绝不破坏开发者本地代码：

1. **受控分支校验**：仅在 `main` / `master`（或 `DEV_LEAD_UPDATE_BRANCH` 指定分支）执行，特性分支或游离 `HEAD` 直接跳过（`skipped_branch`）。
2. **干净工作区校验**：`git status --porcelain` 必须为空，有未提交修改直接跳过（`skipped_dirty`）。
3. **仅快进合并**：只执行 `git fetch` + `git merge --ff-only`，本地与远程一旦分叉立即拒绝（`skipped_diverged`），绝不强拉或 rebase 改写历史。
4. **插件漂移自愈与自动 `plugin sync`**：更新或 `--force-sync` 完成后，自动按 `.install-meta.json` 同步侧栏插件副本，并幂等执行一次 `python3 core/cli.py plugin sync` 刷新 SQLite 插件索引（失败严格 Fail-Open，不阻断升级）。

```bash
./update.sh --check               # 只读检查远程新版本与本地插件漂移（可附加 --json）
./update.sh                       # 执行安全快进更新并同步插件与索引
./update.sh --force-sync          # 不访问远程，直接把本地仓库同步到已安装插件副本
```

## 编写并安装你的第一个私有插件（以 `local-daily-brief` 为例）

当你希望按团队习惯增加日报汇总、内部工单同步或自定义巡检时，无需修改 `dev-lead` 仓库代码——直接照着仓库里的示范模板 `plugins/examples/local-daily-brief/` 建一个私有插件装进 `~/.local/share/dev-lead/plugins/`，与 `./update.sh` 完全隔离。

### 1. 示范模板目录结构

```text
plugins/examples/local-daily-brief/
├── dev-lead-plugin.json        # 插件清单（声明 ID、版本区间、权限、CLI 命令与面板槽位）
└── bin/
    └── run.py                  # 标准库 Python 脚本（stdin 读 JSON -> stdout 输出 result + effects）
```

### 2. 清单关键字段速览（`dev-lead-plugin.json`）

```json
{
  "manifestVersion": 1,
  "id": "local.daily-brief",
  "name": "本地研发日报简报",
  "version": "1.0.0",
  "dataSchemaVersion": 1,
  "compatibility": {
    "pluginApiVersion": ">=1.0 <2.0",
    "minKernelVersion": "0.0.1",
    "requiredCapabilities": ["cli.command.v1", "ui_state.v1"],
    "optionalCapabilities": ["kv.v1"]
  },
  "runtime": {
    "mode": "subprocess_stdio",
    "entry": "bin/run.py",
    "interpreter": "python3",
    "timeoutMs": 10000,
    "failurePolicy": "fail_open"
  },
  "permissions": {
    "kernel": ["ui_state.own", "kv.own", "tasks.read", "decisions.read"],
    "env": []
  },
  "contributes": {
    "cliCommands": [{ "name": "daily-brief", "summary": "汇总在途任务与待拍板并写入日报卡片" }],
    "panelSlots": [{ "slot": "overview_card", "cardId": "local-daily-brief", "title": "今日研发简报" }]
  }
}
```

编写清单时记住四条硬规矩：
- `id` 格式为 `<namespace>.<kebab-name>`，禁止使用 `builtin.` 前缀；
- `compatibility.pluginApiVersion` 必须写明闭区间（例如 `>=1.0 <2.0`），禁止 `*` / `x` 通配或无上限范围；
- 写入 `effects.uiSlots` 的每张卡片必须携带纯文本 `fallbackText`，保证低版本面板遇到未来新 `kind` 时能安全降级；
- 需要面板按钮触发动作时，必须在 `panelSlots[*].allowedActions` 显式声明白名单动作 ID，未声明动作会被内核 `403` 拦截。

### 3. 安装、运行、体检与零残留卸载

```bash
# 1. 从本地目录安装到 ~/.local/share/dev-lead/plugins/
python3 core/cli.py plugin install ./plugins/examples/local-daily-brief --approve-permissions

# 2. 运行插件提供的扩展子命令（通过单事务 effects 写入 KV 与巡检提醒）
python3 core/cli.py x daily-brief
python3 core/cli.py x daily-brief --lead dev-lead-core

# 3. 检查全部插件状态与健康度
python3 core/cli.py plugin doctor

# 4. 彻底卸载并清空该插件在 4 张隔离表与私有目录的全部数据（绝不动核心 7 张业务表）
python3 core/cli.py plugin uninstall local.daily-brief --purge-data
```

## 跨端接管与声明式异步投递机制

四端及自定义客户端插件共用 `~/.local/share/dev-lead/dev-lead.db`，因此你可以在任意客户端随时接管同一个大管家实例。

### 归属切换与硬闸门写保护

- 接管实例时，Hook 在单事务中把新会话的 `session_id`、`harness`、`cwd` 和时间戳更新进 `dev-lead.db` 的 `instances` 与 `session_bindings` 表。
- 旧客户端的旧窗口一旦尝试调用写文件、命令或派单工具，其原生 `PreToolUse` / `preToolUse` Hook 会调用 `core/gate.py` 立刻拦截（`owner_mismatch`），防止跨端并发冲突。

### 面板决策如何按清单投递到不同客户端

`lib/infra/transport.mjs` 读取插件清单与快照 `harnesses` 的 `transportSpec` 统一分发，同步写入 `pending_ack` 与 `events` 审计表：

| 目标客户端 | 声明式默认通道 | 可选增强 / 自动降级 |
|---|---|---|
| **Antigravity** | `agentapi`（实时调用 `agentapi send-message --as-user` 送入目标会话） | `agentapi` 不可用时默认自动降级写入 SQLite `inbox`（设 `DEV_LEAD_INBOX_FALLBACK=0` 关闭） |
| **Claude Code** | `inbox_queued`（原子写入 SQLite `inbox` 表） | 设置 `DEV_LEAD_CLAUDE_CLI_DISPATCH=1` 时，入库后以 `detached + unref()` 非阻塞唤醒 `claude --resume <id> -p ...` |
| **Codex** | `inbox_queued`（原子写入 SQLite `inbox` 表） | 设置 `DEV_LEAD_CODEX_CLI_DISPATCH=1` 时，入库后以 `detached + unref()` 非阻塞唤醒 `codex exec resume <id> ...` |
| **Cursor** | `inbox_queued`（原子写入 SQLite `inbox` 表） | 直接原子入库，无额外 CLI 依赖 |
| **自定义客户端插件** | 按插件 `dev-lead-plugin.json` 的 `transportSpec` 自动执行 | 零改动即可复用 `inbox_queued` 与模板化非阻塞 CLI 唤醒 |

## 项目自身工程纪律

如果你希望基于 `dev-lead` 向主仓库提 PR，请遵循仓库自带的零依赖、机器可执行工程规范（详见 [CONTRIBUTING.md](../../CONTRIBUTING.md) 与 [.dev-lead.md](../../.dev-lead.md)）。

### `dev` / `main` 轻量双轨分支模型

| 分支 | 角色 | 流转规则 |
|---|---|---|
| `main` | 受保护稳定发布主干（也是 `./update.sh` 默认更新源） | 始终可发布、CI 全绿；默认禁止直推（仅紧急情况允许 `DEV_LEAD_ALLOW_MAIN_PUSH=1` 放行 fast-forward）、永久禁止强推或删除；统一经 `dev -> main` PR 合入并打 `vX.Y.Z` tag 发布 |
| `dev` | 日常快速开发主干 | 常规迭代与修复直接合入或推送 `dev`，禁止删除与强推 |
| `<type>/<short-kebab-topic>` | 跨多天大特性或并行重构分支 | 从 `dev` 切出并合回 `dev`；分支前缀须满足 `feat\|fix\|refactor\|perf\|ui\|polish\|docs\|test\|chore\|ci\|build\|release` |

### Conventional Commits 提交规范

- **格式**：`<type>(<scope>): <subject>` 或 `<type>: <subject>`（破坏性变更可在冒号前加 `!`）。
- **允许的 `type`**：`feat`、`fix`、`refactor`、`perf`、`ui`、`polish`、`docs`、`test`、`chore`、`ci`、`build`、`revert`。
- **标题约束**：建议 ≤ 72 字符（硬上限 100 字符），禁止句末句号（`.` / `。`），禁止 `wip`、`tmp`、`update`、`fix bug`、`修改`、`测试` 等无意义占位标题。

### 500 行棘轮、AST 依赖门禁、业务词禁令与清单机检

`scripts/check-standards.py` 配合 `scripts/standards_architecture.py` 与 `scripts/standards_plugins.py` 提供零外部依赖的机器防线：
- **单文件 ≤ 500 行硬上限 + 只减不增棘轮（`--file-size`）**：覆盖 `core/`、`runtime/`、`hooks/`、`plugins/harnesses/`、`plugins/extensions/`、`plugins/builtin/`、`plugins/examples/`、`scripts/` 与面板前后端全部源码；所有新文件与其余文件严格 **≤ 500 行**，现存 29 个 507–936 行高内聚文件按精确行数锁入 `LEGACY_LINE_LIMITS`（只减不增，涨 1 行即 FAIL，拒绝机械拆碎）；
- **AST 依赖方向门禁（`--layer-deps`，零豁免）**：禁止 `core/` 静态、越界相对或动态加载 `plugins|hooks|runtime`，禁止 `runtime/` 静态导入 `hooks|plugins.builtin|plugins.harnesses`；
- **微内核业务词禁令（`--core-terms`，零豁免）**：禁止 `core/` 出现 16 个业务与个人工具词（`sim-mgr`、`adb`、`hdc`、`flutter`、`cnb.cool`、`wb-wecom`、`lark-cli` 等及其变体），并同步对 `runtime/` 执行旧内部协议禁词零容忍扫描；
- **插件与扩展清单机检（`--plugin-manifests`）**：全量校验 **14 份 `dev-lead-plugin.json`** 与 **3 份 `dev-lead-extension.json`**。

克隆仓库后执行一次即可启用本地门禁：

```bash
git config core.hooksPath .githooks
```

| 防线 | 检查内容 |
|---|---|
| **`.githooks/pre-commit`** | 运行 `scripts/check-standards.py --staged`，阻断 `.owner`、`.owner.json`、`.env`、`*.pem`、`*.key` 等敏感/运行态文件、> 1 MiB 大文件、Shell CRLF 换行，并对暂存 Shell 脚本执行 `bash -n`。 |
| **`.githooks/commit-msg`** | 运行 `scripts/check-standards.py --commit-msg`，校验 Conventional Commits 标题格式。 |
| **`.githooks/pre-push`** | 默认阻断直推 `main`/`master`、永久阻断删除或强推 `main`/`master`/`dev`；执行 `--all`（校验分支名、四处版本号强一致及插件 `minKernelVersion`、`SKILL.md` 与 `hooks/dev-lead-hook.py` 恢复锚点 SSOT 同步、≤ 500 行单文件棘轮、14 份插件清单 + 3 份扩展清单、AST 依赖方向与核心业务词禁令）；推送 `vX.Y.Z` tag 时自动校验 `--tag`。 |
| **GitHub Actions CI（`.github/workflows/ci.yml`）** | 在 `main` 与 `dev` 的 push/PR 上，基于 Python 3.12 + Node 22 自动执行规范校验（含插件清单与提交范围检查）、全部 Shell 脚本 `bash -n`、3 份面板 JSON 清单校验、双页官网构建烟雾测试、全量 Python `unittest` 与 Node `node --test tests/*.mjs`。 |
