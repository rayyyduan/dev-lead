# 高级运维、总管模式、通信中心与四端矩阵（`advanced-ops`）

> 适用场景：启用多仓库总管模式、使用 Message Center 跨管家/外部通道通信、执行会话全景换班或排查多客户端差异时按需读取。

## 1. 总管模式（`role: meta`，L1 → L2 → L3）

面向多仓库、多领域并行的研发协作：

- **启用/切换**：新建 `/dev-lead --role meta director`，或切换既有实例 `python3 core/cli.py instance upsert --name <lead> --role meta`。
- **L1 调度铁律**：
  - 总管恢复锚点自动注入 `[总管全局名录（L1 渐进式注册表）]`，**严禁通读各领域大管家 `state.md` 全文**（`PreToolUse` 硬拦截；允许只读各领域 `reports/*.summary.md`）。
  - 跨领域拆单优先调用 MCP `devlead_task_dispatch`（或 CLI `python3 core/cli.py dispatch --from <meta> --to <lead> --title "..." --body "..." [--ext-ref ...]`），原子建单带 `ext_ref` 防撞单，并经消息中心主动唤醒在线目标；目标离线或 Cursor 端由 Hook 原子拾取 `mc_deliveries`，绝不重复投递。
  - 新建普通实例后，首轮执行 `python3 core/cli.py instance upsert --name <lead> --scope "..." --repo <path> --keyword ...` 补齐路由画像，方便后续新窗口零 Token 精准路由。

## 2. Message Center 跨管家通信与通道绑定

- **跨管家与外部通道消息**：优先 MCP `devlead_message_send` / `devlead_message_reply` / `devlead_message_status`，或使用与 Prompt 尾部单行 JSON 字段 1:1 对齐的 CLI：
  - `python3 core/cli.py comm reply --message-id <message_id> --reply-token <reply_token> "正文"`
  - `python3 core/cli.py comm history --chat-id <chat_id>`
  - `python3 core/cli.py comm send --chat-id <chat_id> "正文"`（外部会话传 `group_N`/`dm_N`，内部跨管家统一传 `lead_<名>`；`comm history` 仅支持外部通道会话）
- **因果链与防回声**：每条消息受 `rootId` 因果链预算（跳数/条数/频控）与 `reply_policy` 约束；回复消息通过可信会话归属与 `reply_route_json` 一次性精准投递回原渠道/原群聊。
- **通道绑定**：使用 `devlead_channel_bind` / `devlead_channel_list` 维护 M:N 绑定（优先级：专属机器人 > 线程粘性 > `@管家名` 前缀 > 通道默认路由；无匹配或冲突均 Fail-Closed）。

## 3. 会话全景 PA、名牌与长期记忆治理

- **统一会话全景 PA**：优先 MCP `devlead_sessions`（`action: "list" | "handoff" | "archive_done"`，默认 `dry_run: true`），CLI：`python3 core/cli.py session list|handoff|archive-done`。
  - `list`：按 `running` / `waiting_decision` / `stalled` / `archivable` / `orphan` 五类归档。
  - `handoff`：生成 ≤2,500 Token 交接胶囊，拉起全新 `🐱 <lead>` 会话并归档旧窗。
- **会话名牌与旧窗锁定**：
  - 仅在真正改名生效并调用 `python3 core/cli.py instance mark-renamed ...`（或客户端同步匹配标题）后写入 `renamed_for`。
  - 若 Hook 提示本实例已被新窗接管，立刻停止操作并简短告知用户；需夺回控制权时发 `/dev-lead <name>`。
- **长期记忆与跨会话转录**：
  - 记忆写入走 `devlead_memory_add` / `memory add|distill`（强制 `source_ref`；`distill` 默认落 `candidate`，需 `promote` 后才进入默认召回，`forget` 写墓碑防复活，`audit` 查整理门禁）。
  - 跨会话检索走 `devlead_transcript_search`（自动排除当前会话）+ `devlead_transcript_read`（按 `session_id` + `seq` 分页精读），CLI：`python3 core/cli.py transcript ...`。

## 4. 四端 Harness 能力矩阵

`./install.sh`（默认 `--harness auto`）按 `plugins/builtin/harness-*/` 清单无损接入四端；四端共用 `~/.local/share/dev-lead/dev-lead.db`，跨端接管时旧端 `PreToolUse` 自动触发 `owner_mismatch` 硬闸门：

| Harness | 原生 Hook 与配置 | 子代理与续问映射 | 回复风格与改名（诚实降级） | 决策面板入口 |
|---|---|---|---|---|
| **Antigravity** | `~/.gemini/config/hooks.json`（`PreInvocation` / `PreToolUse`） | `invoke_subagent`（`Model: "flash"` / `inherit`）+ `send_message` + `manage_subagents(list)` | 默认 `cat-latex`、`user_markdown` 提醒与 `conversations` 自动改名 | 侧栏 `[Dev Lead](sidecar://dev-lead-panel/panel/)` |
| **Claude Code** | `~/.claude/settings.json`（`UserPromptSubmit` / `SessionStart[compact]` / `PreToolUse`） | `Agent` / `Task`（轻量 `haiku`，深度主模型；支持 `resume` 续问），已软链 `devlead_{scout,worker,reviewer}.md` | 自动降级 `cat-plain`；提示手动 `/rename` | `./scripts/dev-lead-panel.sh --open` |
| **Codex** | `~/.codex/hooks.json`（附 `--harness codex`） | 原生子代理工具（如 `spawn_agent` / `send_input`），同样遵守双文件简报 | 自动降级 `cat-plain`；无自动改名 API | `./scripts/dev-lead-panel.sh --open` |
| **Cursor** | `~/.cursor/hooks.json`（`beforeSubmitPrompt` / `preToolUse`） | Cursor Agent / Subagent 或独立会话，按 `reports/<id>.summary.md` 核收 | 自动降级 `cat-plain`；提示侧栏手动改名 | `./scripts/dev-lead-panel.sh --open` |
