# 核心工作流、多管家、插件与云端同步

> 从单个任务的调查、隔离执行与简报验收，到 SQLite WAL Schema v8 纯微内核、结构化长期记忆 FTS5、`PreToolUse` 内核红线与插件闸门、内置 13 个插件、多机云端状态同步、防撞单移交、总管三层分工与 Watchdog 5 态监控，完整掌握 `dev-lead` 的协作机制。

## 单实例完整生命周期

一个成熟的大管家实例会沿着五个清晰阶段循环运转，且每一步的状态变化都会**事件发生即写入内核**（绝不拖到压缩前补记）：

```text
接单记账 ──▶ 调查对齐（待拍板） ──▶ 子代理隔离执行 ──▶ ≤8 行简报验收 ──▶ 交付清理
```

### 1. 接单与记账

收到新需求或后台监听捕获的新单后，大管家立即通过 `python3 core/cli.py task create` 在 `dev-lead.db` 记下一条结构化任务（包含稳定任务号如 `T17`、外部单号 `ext_ref`、子代理 ID、模型档位、前置依赖、启动时间与预期简报路径）。内核提交事务后会自动刷新只读 `<name>/state.md`，看起来直观清爽：

```markdown
<!-- dev-lead:projection:readonly -->
## 进行中
- **T17** 修复大文件转存超限提示（`#1042` | `agent=conv-a1b2 [flash]` | `started:2026-12-25 10:30` | `reports/T17-1.summary.md`）
- **T18** 补齐转存接口集成测试（`after:T17` | 排期中）
```

### 2. 调查与方案对齐

- **先查因，再动手**：收到 Bug 时先派只读子代理核实源码、日志和附件，拿齐根因与处理建议再一次性汇报；非 Bug 用证据直接驳回或转派，绝不盲目改代码。
- **一事一条先入账再提问（回复必带 `P#`）**：架构或范围敏感的改动、需要你取舍的方案，严禁在普通解答或异步汇报末尾顺嘴夹带未入账的二选一；大管家必须先按「一事一条」调用 `core/cli.py decision create` 落盘拿到自动分配的 `P#` 编号（支持极简 `--opt` 语法与省略 `--decision-id` 自动递增分配 `P1` / `P2` ...），再在回复中带着对应 `P#` 编号列出选项：

```bash
python3 core/cli.py decision create \
  --lead frontend \
  --title "修复大文件转存的超限提示，并重发 PR？" \
  --body "直传入口已有校验，转存入口漏校验会报错。仅改前端校验和提示，协议不变。" \
  --opt "A*: 修复并重发 PR | 补充校验与提示文案" \
  --opt "B: 暂不修改"
```

内核提交后自动投影到只读 `state.md` 的 `## 待拍板`：

```markdown
## 待拍板
- **P1 · 修复大文件转存的超限提示，并重发 PR？** [#1042](https://example.com/issues/1042) `since:2026-12-24 19:15`
  - 背景：直传入口已有校验，转存入口漏校验会报错。仅改前端校验和提示，协议不变。
  - 证据：[录屏 0:18](/abs/path/demo.mp4) | [详报](reports/T3-1.md)
  - 选项：★ 修复并重发 PR | 暂不修改
```

- **永不自动淘汰**：待拍板条目不会因为时间久或数量多而被自动删除，只有在你拍板（通过对话或决策面板发来 `[拍板 ...]`）或明确作废后，由大管家精准执行并调用 `core/cli.py decision resolve` 结单，再把结论与原因记入 `## 关键决策`，防止旧方案反复冒头。

### 3. 主对话分流边界、子代理隔离执行与模型分流

大管家按上下文噪音与耗时决定「直接做」还是「委托子代理」，遵循四条硬规则：

- **主对话直办与子代理委派分流**：
  - **主对话直接做（快、零冷启动、不污染主上下文）**：已有结论直接回答；查询当前状态（分支、`HEAD`、工作区是否干净、子代理在线、本地配置）；点状低噪音查询或单步极轻操作（已知精确路径的 1–2 个小文件速查、输出极短的单条 CLI 命令如 `git pull` / `sync now` / `plugin doctor`、更新状态或改配置几行）。
  - **必须委托子代理（守住主对话小上下文、不卡主线程、保独立视角）**：高噪音读取（跨文件检索、全仓摸底、翻大段日志、看视频、根因深挖）、耗时或刷屏操作（跑构建、全量测试套件、打包、模拟器操控与录屏）、正式写码与多任务并行（多文件开发、重构、写测试与文档、并发多线任务），以及独立代码审查与验收复核。
- **同一调查优先续问，职责切换再新建**：围绕同一调查追问根因、补充证据、核对设计动机或评估影响范围，一律续问原子代理（如 Antigravity 的 `send_message`、Claude Code 的 `resume`、Codex 的 `send_input`），不设次数上限；只有在独立新任务、职责切换（只读调查转改码、开发转合入/解冲突）、独立复核或原代理不可用时才新建子代理。压缩或换窗后首次续问前，先通过 `manage_subagents(list)` 确认原代理仍在线。
- **按轻重独立选模型提速**：
  - 边界明确的轻量活（查状态/Issue/PR/CI、搜日志定位、按定稿改小配置/文档/单测、跑构建验证、代调外部 CLI）显式下放轻量模型（如 Antigravity `Model: "flash"`，Claude Code `haiku`），记为 `agent=<ID> [flash]`；
  - 根因深挖、改核心业务逻辑、架构方案、独立复核或解复杂冲突一律走主力模型（`inherit`），拿不准绝不降档；
  - `[flash]` 代理只承接同档轻量追问，一旦追问升级为深度排查或方案推理，立即另起主力模型代理并附上已有报告路径；主力模型代理改完代码则可直接续问顺手收尾（发 PR/MR、补评论、按评审小修）。
- **安全并行与资源隔离**：文件互不冲突的任务可隔离工作区并行推进；合并主干、同 worktree 写操作与测试设备使用保持串行受控，严禁触碰 `preferences.md` 中的受保护真机。

### 4. 派单边界、审查三问与诚实验证

- **派单边界与禁嵌套监听**：派发写码或重构子代理时，prompt 必带 `WHERE`（可写文件/目录白名单）与 `DON'T`（明确禁区，范围外技术债只记不改）；严禁子代理嵌套拉起常驻后台监听（CI/定时监听统一由主对话异步登记）。
- **双文件交付与改动审查三问**：每次派单约定子代理把完整分析、改动列表、**「改动审查三问」**（对外接口与调用方是否已查 / 空值与边界是否覆盖 / 根治还是临时绕过）与验证证据写入 `~/.local/share/dev-lead/<name>/reports/<id>.md`，收尾前写入 **≤ 8 行**的 `reports/<id>.summary.md`（结论、根因/改动、影响、验证级别、详报路径），并且**只向主对话回传这份简报**。
- **独立审校与 1 轮收敛**：`devlead_reviewer` 默认按「改动审查三问」与「实证 Blocker 铁律」（`P0/P1` 必附 `file:line` 与复现/探针实证，禁凭 `P3 Nit` 或范围外旧债打回）进行清白视角审校，支持 `APPROVE` / `APPROVE_WITH_NITS`（1–3 处微调原代理补修后主控直验 Diff 收口，不强开 R2）/ `CHANGES_REQUESTED` / `BLOCKED`，2 轮封顶防拉锯，并支持指定异构模型交叉复核。
- **诚实验证**：`TEST_VERIFIED` 表示静态检查、单测或集成测试通过；`RUNTIME_VERIFIED` 表示已在真实运行态核验通过（涉及界面与交互改动必须提供录屏或浏览器实拍等真实运行证据）。

### 5. 交付清理与活状态瘦身

确认 PR/MR 合入、清理临时 worktree 并释放设备后，通过 `core/cli.py task complete` 结单。结单时内核自动释放该任务自身的 `("task", task_id)` 活跃租约，并核对同一大管家下是否仍有未释放的活跃 `device` / `worktree` 租约；若有遗留，在返回 JSON 与 `task receipt` 中显式返回 `remainingLeases` 与 `teardownWarning` 提醒及时释放。结单后只读 `state.md` 投影自动移除已完成任务，长期精炼在约 **500–1000 字**。后台监听项（如盯 CI 或盯新单）只记录目标与条件在实例监听列表中，不创建系统常驻守护进程，换窗时按需恢复。

## 本地活状态结构（`~/.local/share/dev-lead/`）

所有持久状态与用户私有插件均保存在 `~/.local/share/dev-lead/`（可通过 `DEV_LEAD_HOME` 自定义）。核心结构化状态、长期记忆与插件隔离表集中在单一 SQLite WAL Schema v8 数据库中，敏感文件默认 `0600` 权限：

```text
~/.local/share/dev-lead/
├── dev-lead.db                 # SQLite WAL Schema v8（核心表 + 硬内核 5 表 + memories/FTS5 + mc_* + 4 张隔离插件表，0600）
├── dev-lead.db.bak-v<old>      # 触发 Schema 自动顺序迁移（如 v7→v8）时通过 conn.backup() 生成的热备（0600）
├── dev-lead.sock               # 本地常驻 UDS 控制面套接字（0600，配合 Go 原生 Hook 消除热路径冷启动）
├── bin/dev-lead-hook           # Go 原生 Hook 二进制（./install.sh --native-hook 自动编译）
├── dev-lead.db.bak-pre-sync    # 每次云同步拉取/离线导入落盘前自动生成的滚动热备（0600）
├── .rev                        # 单文件变更信号（内核事务提交后原子递增，驱动面板 80ms 防抖推送 SSE）
├── .pump.lock                  # 异步事件泵非阻塞单工锁（0600）
├── preferences.md              # L1 全局长期偏好、回复风格与自动更新策略（纯 Markdown，可手改、可云同步）
├── local.md                    # L2 本机私有规则、受保护设备与本机覆写（纯 Markdown，可手改、永不云同步）
├── preferences.conflict-*.md   # 多机同步双端修改 preferences.md 时的自动冲突全文备份（0600，按需生成）
├── .install-meta.json          # 安装来源仓库、Harness 与安装选项（0600）
├── .update-check.json          # 更新检查节流缓存（默认 12 小时节流，0600）
├── .panel-url                  # 决策面板运行期写入的带 Token 本机地址（0600）
├── plugins/                    # 用户级私有插件目录（含 <plugin-id>/dev-lead-plugin.json，与 ./update.sh 隔离）
└── <name>/
    ├── state.md                # 单向只读 Markdown 投影（含 <!-- dev-lead:projection:readonly --> 标记，禁止直接手改）
    ├── evidences/
    │   └── <sha256[:16]>.log   # `core/cli.py run` 留存的 0600 原始执行日志（按内容 SHA-256 寻址）
    └── reports/
        ├── <id>.md             # 子代理完整调查/验证报告（纯 Markdown，主对话禁读全文）
        └── <id>.summary.md     # ≤ 8 行简短结论（主对话只读此文件）
```

> 所有受支持客户端的会话绑定均统一记录在 `dev-lead.db` 的 `session_bindings` 表中（Antigravity 仍兼容旧的 `<artifactDirectoryPath>/scratch/.dev-lead` 自动导入）；普通未绑定对话不会触发任何干扰。

## 硬内核命令：证据门禁、`run` 存证、`lease` 租约与可靠投递

为杜绝任务虚假完成、跨会话覆写和拍板丢单，内核提供六组常用命令：

```bash
# 1. 创建带类型的任务（general / code / ui / investigation / docs / ops）
python3 core/cli.py task create --lead work --code T42 --title "修复登录态刷新" --type code

# 2. 确定性直跑并自动存证（全量日志写 evidences/<sha256>.log，stdout 只输出紧凑 JSON）
python3 core/cli.py run --lead work --task-id <task_id> --kind test --cwd /path/to/repo -- python3 -m unittest

# 3. 验收结单与查看交付凭据（code 至少需 TEST_VERIFIED，ui 至少需 RUNTIME_VERIFIED；改代码后旧证据自动作废）
python3 core/cli.py task deliver --task-id <task_id> --cwd /path/to/repo
python3 core/cli.py task receipt --task-id <task_id> --cwd /path/to/repo
python3 core/cli.py task archive --task-id <task_id>

# 4. 独占租约 Lease(epoch)（task / device / worktree；接管递增 epoch，旧 epoch 写入直接拒；task complete 自动释放 task 租约并核对遗留 device/worktree）
python3 core/cli.py lease acquire --resource-type task --resource-id <task_id> --owner-session <sid> --owner-lead work
python3 core/cli.py lease renew --resource-type task --resource-id <task_id> --epoch 1
python3 core/cli.py lease release --resource-type task --resource-id <task_id> --epoch 1
python3 core/cli.py lease list

# 5. 双态决策投递、服务端 5 秒撤回与租约领取（超时自动重领，防崩溃丢指令）
python3 core/cli.py decision-submit --key work::P1 --option "方案 A" --request-id req-001 --expected-version 1
python3 core/cli.py decision-undo --delivery-id <delivery_id>
python3 core/cli.py delivery claim --lead work --session-id <sid>
python3 core/cli.py delivery ack --delivery-id <delivery_id> --session-id <sid>
python3 core/cli.py delivery finish --delivery-id <delivery_id> --state applied --resolve

# 6. 结构化长期记忆与中英文 FTS5 检索（强制非空 --source-ref，单次召回 ≤ 500 Token）
python3 core/cli.py memory add --lead work --kind lesson --title "受保护设备铁律" --content "严禁触碰 local.md 登记的真机" --source-ref "doc:local-rules"
python3 core/cli.py memory search --lead work --query "受保护设备" --budget 500
python3 core/cli.py memory supersede --old-id <mem_id> --content "新版设备隔离规范" --source-ref "adr:0007"
python3 core/cli.py memory distill --task-id <task_id> --kind lesson --title "归档经验" --content "按 revision 核验证据"  # 默认写入 candidate，不污染默认召回；加 --auto-promote 可直接生效
python3 core/cli.py memory candidates --lead work
python3 core/cli.py memory promote --id <mem_id>
python3 core/cli.py memory reject --id <mem_id>
python3 core/cli.py memory list --lead work
```

> 通用 `core/cli.py task update --status done` 已被硬拦截（返回 `INVALID_STATE_TRANSITION`），结单必须走 `task complete` 或 `task deliver`。确需人工跳过证据门禁时可显式加 `--force`，内核会自动落库 `completion_gate_bypassed` 审计事件。

## 原生 MCP Server、专职 Subagents 与统一会话 PA

安装 `./install.sh` 后（除非传 `--no-mcp`），Antigravity（`~/.gemini/config/mcp_config.json`）、Cursor（`~/.cursor/mcp.json`）与 Claude Code（`~/.claude.json`）会自动注册本地零外依 `dev-lead` stdio MCP Server（`scripts/dev-lead-mcp.sh`，共 18 个强类型原生工具与 2 个资源），高频结构化读写可直接调用：

| MCP 工具 / 资源 | 对应能力与约束 |
|---|---|
| `devlead_overview` / `devlead://overview` | 查看全局或指定大管家的实例、活跃任务、待拍板、Watchdog 告警与 `doctor` 体检（含启动 `contextBill`） |
| `devlead://lead/{lead}/context` | 调用 `context.build()` 返回硬控 ≤ 2,500 Token 的精准恢复上下文（保底置顶 `instance.rules_md`） |
| `devlead_task_capture` / `devlead_task_update` / `devlead_task_dispatch` / `devlead_task_complete` | 建单、走状态机更新（禁直接改 `done`）、跨管家派单（防撞单 + 经通信中心主动唤醒目标）、过 `verification.py` 证据门禁结单并返 `receipt`（自动释放任务租约并提示遗留 `device`/`worktree` 租约） |
| `devlead_decision_open` / `devlead_decision_resolve` | 强类型发起待拍板（省 `decision_id` 自动递增 `P#`）与结案 |
| `devlead_run_evidence` | 确定性执行命令，全量日志 SHA-256 落盘 `0600`，仅返 ≤ 10 行摘要 + `evidence_id` |
| `devlead_memory_add` / `devlead_memory_search` | 沉淀带 `source_ref` 溯源记忆（支持 `supersede_id` 与可选 `candidate: true`）与 ≤ 500 Token FTS5 召回 |
| `devlead_sessions` | 统一会话全景 PA（`list` / `handoff` / `archive_done`，默认 `dry_run: true`） |
| `devlead_message_send` / `devlead_message_reply` / `devlead_message_status` / `devlead_channel_bind` / `devlead_channel_list` | 通道无关通信中心 5 件套：带可信 `ActorContext` 确定归因收发/回复消息、查投递状态与维护 M:N 通道绑定 |
| `devlead_transcript_search` / `devlead_transcript_read` | 零模型跨会话转录检索与两段式按需读取原文片段 |

CLI 侧等价会话 PA 命令：

```bash
python3 core/cli.py session list --idle-minutes 30
python3 core/cli.py session handoff --lead work --dry-run   # 确认后去掉 --dry-run 建新窗并归档旧窗
python3 core/cli.py session archive-done --idle-minutes 30 # 默认预览，传 --apply 真正归档
```

同时，`plugins/dev-lead-panel/agents/` 内置了三份原生专职子代理定义（安装 Claude Code 时同步软链至 `~/.claude/agents/`）：`devlead_scout` 专职只读检索、日志排查与根因定位；`devlead_worker` 专职代码实现与重构（固化 `WHERE`/`DON'T`、先查复用、「改动审查三问」与安全禁区）；`devlead_reviewer` 专职独立代码审查（内置实证 Blocker 铁律、`APPROVE_WITH_NITS`、1–2 轮收敛封顶与异构模型复核），均已固化 `reports/<id>.md` + ≤ 8 行 `reports/<id>.summary.md` 双文件交付协议。规范文档同步拆分为极薄常驻 `skills/dev-lead/SKILL.md` 与 4 份按需 `references/*.md` 卡片，并可通过 `core/cli.py doctor` 查看启动 `contextBill` Token 账单。

## 微内核插件体系与内置 13 个插件

`dev-lead` 将客户端适配、云端状态同步、安全规则、外部工单同步、异步通知与健康巡检统一收编到微内核插件底座（`runtime/plugins/`）。

### 三层发现与安全信任墙

插件按固定顺序三层发现，同 ID 遵循「内置不可覆盖」铁律：

1. **内置层（`plugins/builtin/`）**：随仓库交付的 13 个官方插件，`builtin.*` 命名空间严禁外部覆写。
2. **用户层（`$DEV_LEAD_HOME/plugins/`）**：你在本机安装或自研的私有插件，与仓库 `./update.sh` 升级完全隔离。
3. **工作区层（`<workspace>/.dev-lead/plugins/`）**：随项目仓库共享的团队插件——纯 `declarative` 声明式规则可直接生效；凡包含可执行代码（`inproc_python` / `subprocess_stdio`）的插件默认置为 `untrusted` 挂起，必须人工核查后执行 `python3 core/cli.py plugin trust <id> --workspace <path>` 锁定目录树 SHA-256 指纹，文件一旦被改动立即自动退回 `untrusted`。

### 内置 13 个插件速查

| 插件 ID | 类别 | 运行形态 / 策略 | 核心能力与入口 |
|---|---|---|---|
| `builtin.harness-antigravity` | 客户端 | `inproc_python` / `fail_open` | Antigravity 原生 Hook、KaTeX 时间条、`user_markdown` 与 `agentapi` 投递 |
| `builtin.harness-claude` | 客户端 | `inproc_python` / `fail_open` | Claude Code Hook、transcript 增量扫描、SQLite `inbox` 与可选 CLI 唤醒 |
| `builtin.harness-codex` | 客户端 | `inproc_python` / `fail_open` | OpenAI Codex Hook、rollout 增量扫描、SQLite `inbox` 与可选 CLI 唤醒 |
| `builtin.harness-cursor` | 客户端 | `inproc_python` / `fail_open` | Cursor `beforeSubmitPrompt` / `sessionStart` / `preToolUse` 与 SQLite `inbox` 投递 |
| `builtin.sync-github` | 云同步 | `subprocess_stdio` / `fail_open` | GitHub Contents API Token / 本机 `gh` CLI 自动回退，SHA 409/422 冲突检测、公开库警告；后端 ID `github`，面板按钮 `sync_now` |
| `builtin.sync-s3` | 云同步 | `subprocess_stdio` / `fail_open` | 纯标准库 AWS SigV4，兼容 AWS S3 / R2 / MinIO / 阿里云 OSS / 腾讯云 COS / B2，`If-Match`/`If-None-Match` 条件写；后端 ID `s3`，面板按钮 `sync_now` |
| `builtin.sync-webdav` | 云同步 | `subprocess_stdio` / `fail_open` | 兼容坚果云 / Nextcloud / 群晖等标准 WebDAV，Bearer / Basic 鉴权、逐级 `MKCOL` 建目录与 ETag 冲突检测；后端 ID `webdav`，面板按钮 `sync_now` |
| `builtin.git-safety-gate` | 安全闸门 | `declarative` / `fail_open` | < 2ms 零代码拦截 `git push --force/-f`、`git reset --hard` 与改写 `.env`（放行 `.env.example/.sample/.template`） |
| `builtin.protected-device-guard` | 安全闸门 | `inproc_python` / `fail_closed` | 优先读取 `local.md` 并叠加 `preferences.md` 与插件配置中的受保护设备，硬拦截未经同意的 `adb`/`hdc`/`idevice*`/`fastboot`/`ssh`/`scp` 操作（放行只读列举） |
| `builtin.github-intake` | 工单 + 巡检 | `subprocess_stdio` / `fail_open` | 调本机 `gh` 拉取指派 Issue 经 `effects.intake` 防撞单入库、巡检滞留 PR 写总览卡；命令 `core/cli.py x github-sync`，面板按钮 `refresh_now` |
| `builtin.webhook-notifier` | 异步通知 | `subprocess_stdio` / `fail_open` | 经游标异步事件泵订阅 `decision_created`/`decision_sent`/`task_stalled`/`patrol_alert`，纯 `urllib.request` 推飞书/Slack/通用 Webhook；面板按钮 `test_ping` |
| `builtin.wecom-notifier` | 异步通知 + 双向通道 | `subprocess_stdio` / `fail_open` | 基于 `channel.v1` 与 `notifier.v1` 对接本机回环企微网关，支持事件通知、群聊原群回复与白名单群免 `@` 旁听；面板按钮 `test_ping` |
| `builtin.repo-health-patrol` | 仓库巡检 | `subprocess_stdio` / `fail_open` | 巡检 > 450 行源码预警、文档 AI 套话回潮、已合入孤儿分支与多余 worktree 并写总览卡；命令 `core/cli.py x health-patrol`，面板按钮 `run_now` |

> 想写自己的私有插件（包括接入第 4 种自定义云同步后端），可参考仓库自带示范模板 `plugins/examples/local-daily-brief/` 与内置 `plugins/builtin/sync-*/`（第 5 章有一步步安装与开发说明）。

### 插件管理命令与扩展子命令 `x <cmd>`

所有插件生命周期、信任授权、巡检与扩展子命令均走 `python3 core/cli.py`：

```bash
# 发现与体检
python3 core/cli.py plugin sync                          # 扫描内置/用户/工作区并同步至 SQLite
python3 core/cli.py plugin list                          # 查看全部插件状态（支持 --status / --layer）
python3 core/cli.py plugin doctor                        # 全量健康体检，输出人话故障原因与修复命令

# 启停与工作区信任
python3 core/cli.py plugin enable builtin.git-safety-gate
python3 core/cli.py plugin disable builtin.git-safety-gate
python3 core/cli.py plugin trust <id> --workspace /path/to/repo

# 本地安装与零残留卸载
python3 core/cli.py plugin install ./plugins/examples/local-daily-brief --approve-permissions
python3 core/cli.py plugin uninstall <id>                # 默认保留 plugin_kv 以便后续重装
python3 core/cli.py plugin uninstall <id> --purge-data   # 单事务清空 4 张插件表与私有目录，永不动核心 7 表

# 手动跑事件泵、巡检与插件扩展子命令
python3 core/cli.py plugin pump-events                   # 立即消费未投递通知事件
python3 core/cli.py plugin run-patrols --force           # 立即跑一遍全部已启用巡检插件
python3 core/cli.py x github-sync                        # 执行 github-intake 提供的同步命令
python3 core/cli.py x health-patrol                      # 执行 repo-health-patrol 仓库体检
python3 core/cli.py x daily-brief --lead dev-lead-core   # 执行 local-daily-brief 日报命令
```

> 内核锁定了 `task`、`decision`、`run`、`lease`、`delivery`、`gate`、`intake`、`plugin`、`sync`、`x` 等保留命令，任何插件都不能劫持核心命令；自定义命令统一收口在 `core/cli.py x <cmd>` 命名空间下。

## 多机云端状态同步（GitHub / S3 / WebDAV 与离线导入导出）

在公司电脑、家用电脑、云端开发机之间切换时，切勿直接把 `dev-lead.db` 丢进同步盘覆盖（会破坏 SQLite WAL 并把本机路径、会话归属串到另一台机器）。`dev-lead` 内置了零外部依赖的 **`sync.v1` 云端状态同步体系**：默认纯本地、零网络；启用后按需显式同步，内核独占 SQLite 写权，存储后端插件只做纯传输。

### 同步边界：哪些数据会同步，哪些坚决留在本机

| 范围 | 具体内容 |
|---|---|
| **同步的便携业务账本** | `preferences.md`、`instances`（实例名/角色/范围/仓库列表/关键词/人设/关键决策）、`tasks`（任务号/标题/状态/`ext_ref`/依赖/子行/模型档位/安全相对 `summary_path`）、`decisions`（待拍板与已结单结论）、`inbox`（消息与消费时间戳）、`tombstones`（90 天删除墓碑） |
| **自动剥离的本机专属状态** | 实例的 `workspace`、`owner_cwd`、`monitors_json`、`owner_session`、`owner_harness`、`owner_updated_at_ms`；任务的 `agent_id` 与绝对或含 `..` 的 `summary_path`；待拍板的 `pending_ack`；收件箱 `meta` 中的 `cwd`/`sessionId`/`conversationId`/`owner`/`workspace`；以及 `session_bindings`、`events`、`plugins`、`plugin_kv`、`plugin_ui_state`、`plugin_cursors` 表 |

> 每台机器只生成匿名随机 `sync.host_id`（形如 `host-<12位十六进制>`），绝不把主机名、系统用户名或内网 IP 写进云端快照。

### 复制即用：三大内置同步后端快速配置

所有凭据（Token / Access Key / Secret Key / 密码）**强制仅从环境变量读取**，`sync configure` 会硬拦截任何敏感键防止明文落盘；所有远程地址默认强制 HTTPS，报错信息自动脱敏为 `[已脱敏]`。

#### 1. GitHub 私有仓库（`builtin.sync-github`，后端 ID `github`）

强烈建议新建一个**私有仓库**（如 `your-name/dev-lead-state`）。`authMode` 默认 `auto`：优先读取 `DEV_LEAD_SYNC_GITHUB_TOKEN` / `GITHUB_TOKEN` / `GH_TOKEN`，若未设置则自动回退本机已登录的 `gh` CLI。

```bash
# 方式 A：直接复用本机已登录的 gh CLI（零额外 Token 配置）
python3 core/cli.py sync configure --backend github \
  --set repo=your-name/dev-lead-state \
  --set branch=main \
  --set path=dev-lead/state.v1.json

# 方式 B：使用环境变量 Token（如 Fine-grained PAT，仅授予目标私有库 Contents Read & Write）
export DEV_LEAD_SYNC_GITHUB_TOKEN="github_pat_xxx"
python3 core/cli.py sync configure --backend github \
  --set repo=your-name/dev-lead-state \
  --set authMode=token

# 探测连通性与仓库隐私检查（公开库会输出明确安全告警），随后执行首次双向同步
python3 core/cli.py sync probe
python3 core/cli.py sync now
```

> 使用 GitHub Enterprise 时可追加 `--set apiBaseUrl=https://ghe.example.com/api/v3`；如用 `gh` CLI 走企业实例，同时设置 `GH_HOST`。

#### 2. S3 兼容对象存储（`builtin.sync-s3`，后端 ID `s3`）

纯 Python 标准库实现 AWS SigV4（`AWS4-HMAC-SHA256`）签名，无需 `boto3`。自定义 `endpoint` 下默认开启 `pathStyle=true`；对要求虚拟主机样式寻址的服务（如阿里云 OSS）显式传 `--set pathStyle=false` 即可。

```bash
# 通用凭据环境变量（也兼容回退 AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY / AWS_SESSION_TOKEN）
export DEV_LEAD_SYNC_S3_ACCESS_KEY_ID="<your-access-key-id>"
export DEV_LEAD_SYNC_S3_SECRET_ACCESS_KEY="<your-secret-access-key>"

# 示例 A：Cloudflare R2（region 填 auto）
python3 core/cli.py sync configure --backend s3 \
  --set bucket=my-dev-lead-sync \
  --set key=dev-lead/state.v1.json \
  --set region=auto \
  --set endpoint=https://<account-id>.r2.cloudflarestorage.com

# 示例 B：阿里云 OSS（开启虚拟主机样式 pathStyle=false）
python3 core/cli.py sync configure --backend s3 \
  --set bucket=my-dev-lead-sync \
  --set region=oss-cn-hangzhou \
  --set endpoint=https://oss-cn-hangzhou.aliyuncs.com \
  --set pathStyle=false

# 示例 C：自建 MinIO（HTTPS 推荐；仅本机调试明文 http:// 时需显式开启 allowInsecureHttp=true）
python3 core/cli.py sync configure --backend s3 \
  --set bucket=dev-lead-sync \
  --set region=us-east-1 \
  --set endpoint=https://minio.example.com
# 本机调试 MinIO：--set endpoint=http://127.0.0.1:9000 --set allowInsecureHttp=true

# 示例 D：原生 AWS S3（endpoint 留空即连 AWS 官方端点）
python3 core/cli.py sync configure --backend s3 \
  --set bucket=my-dev-lead-sync \
  --set region=ap-southeast-1

# 探测并双向同步
python3 core/cli.py sync probe
python3 core/cli.py sync now
```

#### 3. WebDAV 网盘（`builtin.sync-webdav`，后端 ID `webdav`）

支持 Bearer Token（`DEV_LEAD_SYNC_WEBDAV_TOKEN`，优先）与 Basic 鉴权（`DEV_LEAD_SYNC_WEBDAV_USERNAME` 或非敏感配置 `username` + `DEV_LEAD_SYNC_WEBDAV_PASSWORD`），首次推送自动逐级 `MKCOL` 建目录。

```bash
# 示例 A：坚果云（使用坚果云「第三方应用管理」生成的应用专用密码）
export DEV_LEAD_SYNC_WEBDAV_USERNAME="you@example.com"
export DEV_LEAD_SYNC_WEBDAV_PASSWORD="<jianguoyun-app-password>"
python3 core/cli.py sync configure --backend webdav \
  --set baseUrl=https://dav.jianguoyun.com/dav/dev-lead \
  --set path=state.v1.json

# 示例 B：Nextcloud（Basic 应用密码模式；若用 Bearer Token 改为 export DEV_LEAD_SYNC_WEBDAV_TOKEN="..."）
export DEV_LEAD_SYNC_WEBDAV_USERNAME="alice"
export DEV_LEAD_SYNC_WEBDAV_PASSWORD="<nextcloud-app-password>"
python3 core/cli.py sync configure --backend webdav \
  --set baseUrl=https://cloud.example.com/remote.php/dav/files/alice/dev-lead \
  --set path=state.v1.json

# 探测并双向同步
python3 core/cli.py sync probe
python3 core/cli.py sync now
```

### 全部 9 个 `sync` 子命令速查

```bash
python3 core/cli.py sync backends                         # 零网络列出所有已发现同步后端与环境变量就绪度
python3 core/cli.py sync status                           # 纯本地只读查看当前同步后端、上次时间、远端版本与实体计数
python3 core/cli.py sync configure --backend <id> --set k=v  # 保存非敏感配置并设为当前同步后端（也支持 --config-json）
python3 core/cli.py sync configure --disable              # 停用云端同步并自动清理面板 cloud-sync 卡片
python3 core/cli.py sync probe [--backend <id>]           # 探测远端连通性、鉴权与安全告警（零读写副作用）
python3 core/cli.py sync pull [--dry-run]                 # 拉取远端快照并确定性合并到本地（加 --dry-run 只预览不写盘）
python3 core/cli.py sync push [--dry-run] [--message "..."] # 导出并推送快照，遇版本冲突自动 pull->merge->retry（最多 3 次）
python3 core/cli.py sync now [--dry-run] [--message "..."]  # 推荐日常用法：拉取 -> 合并 -> 推送（合并后哈希一致则跳过冗余推送）
python3 core/cli.py sync export --out ~/snapshot.json     # 离线导出 0600 便携快照 JSON
python3 core/cli.py sync import --in ~/snapshot.json [--dry-run]  # 离线校验并合并快照 JSON（写前自动做 0600 热备）
```

> 在另一台机器配置好同一后端与凭据后，运行一次 `python3 core/cli.py sync now`（或在决策面板「在途总览」的 `cloud-sync` 卡片点击「**立即同步**」）即可无损合入全部大管家账本，再按需在本地为各实例绑定本机工作目录。

### 合并规则、冲突保护与并发安全机制

- **信封完整性与前向安全守卫**：快照信封（`Envelope v1`）携带 `contentSha256` 与 `minReaderEnvelopeVersion`；内容被篡改或截断直接拒载；旧内核遇到高版本信封要求更高读取版本时 Fail-Closed 拒绝合并并提示运行 `./update.sh`，未来新增未知字段则宽容忽略。
- **落盘前 `0600` 自动热备 + 单事务原子写库**：每次真正合并落盘前，内核都会先用 `conn.backup()` 生成滚动热备 `~/.local/share/dev-lead/dev-lead.db.bak-pre-sync`（`0600`），随后在单个 `BEGIN IMMEDIATE` 事务中写库、记 `sync_pulled` 审计事件、推进 `.rev` 并刷新受影响实例的只读 `state.md`。
- **90 天删除墓碑防复活**：删除实例、任务或待拍板时，同事务在 `meta_kv['sync.tombstones']` 写入 90 天保留期墓碑；另一台机器即使还留着旧记录，合并时也不会复活已删条目。
- **确定性无损合并与 `ext_ref` 并发去重**：
  - 实例合并保留各自机器的 `workspace`/`monitors`/`owner_*`；
  - 任务按 `updated_at_ms` 合并（同时间戳 `done` > `cancelled` > `active`）；若两台机器并发新建了相同 `ext_ref` 的活跃任务，按确定性规则保留胜出者、自动将重复项标为 `cancelled` 并记录 `task_ext_ref_conflict`，绝不触发 SQLite `UNIQUE(ext_ref)` 报错；
  - 待拍板已 `resolved`/`cancelled` 绝不回滚为 `pending`；`inbox` 按 `id` 并集并单调保留最早 `consumed_at_ms`；
  - `preferences.md` 基于上次同步基线 SHA-256 做三方比对：单端修改自动采纳；双端同时修改时保留较新版，并把被覆盖全文完整备份至 `~/.local/share/dev-lead/preferences.conflict-<timestamp_ms>.md`（`0600`），冲突零丢字。
- **CAS 乐观并发自动重试**：推送遇到远端版本已更新（GitHub 409/422 SHA 冲突、S3 412/409 条件写冲突、WebDAV 412/423 ETag/锁冲突）时，内核自动执行 `fetch → 确定性合并 → 重新导出 → 重试 put`（最多 3 次），防止多机并发推送互相覆盖。

## 多实例并行、`PreToolUse` 硬闸门链与事务防撞单

### 什么时候开多个实例

不同代码库、长期独立专题（如大重构、性能专项）或独立 Bug 池，都建议拆成独立大管家实例（例如 `daily-bugs`、`auth-service`、`mobile-release`）。各实例的任务、待拍板、收件箱和 `reports/` 完全隔离，上下文永不串味。

### `PreToolUse` 内核 4 红线 + 插件安全闸门（`core/gate.py`）

Antigravity、Claude Code 与 Codex 的 `PreToolUse` Hook 采用精确正则 `matcher`，仅在调用写文件、Shell 执行及子代理派发/管理工具时同步触发；高频只读与 UI 工具（如 `read_file`、`view_file`、`grep_search`、`list_dir`、`update_focus`、`update_steps`、`search_web`、`ask_question`、`Read`、`Grep`、`Glob`、`LS`）直接放行、零 Python 冷启开销。`core/gate.py` 保留全部 4 条内核硬红线（含直接调用或经 Shell 跨界访问其他大管家目录时的拦截），工具拦截阶段按严格顺序同步检查两层安全闸门：

1. **第一层：内核 4 条硬红线（永远最先判，返回 `DENY` 立即短路，任何插件无权改判 `ALLOW`）**：

| 硬闸门规则 | 拦截场景 | 解法 |
|---|---|---|
| `owner_mismatch` | 当前会话绑定的实例已被新窗口或其他客户端接管，旧窗口试图写文件、执行命令或派单 | 在新窗口继续工作；若确定夺回控制权，在当前窗口发 `/dev-lead <实例名>` |
| `readonly_projection` | 工具试图直接修改 `dev-lead.db` 或由数据库托管的只读 `<name>/state.md` | 改用 `python3 core/cli.py task\|decision\|instance ...` 更新内核状态 |
| `cross_lead_boundary` | 绑定到实例 A 的会话试图读写 `~/.local/share/dev-lead/B/`（`preferences.md` 始终放行；总管 `role=meta` 仅允许只读其他大管家的 `reports/*.summary.md`） | 如需协作，使用 `core/cli.py dispatch` 派单或 `handoff` 移交，绝不越界读改 |
| `ext_ref_collision` | 派单或写操作命中了外部单号（如 `#1042`、`PROJ-123`），而该单号当前正由另一个大管家活跃持有 | 停止重复处理；若需接手，执行拦截提示中给出的 `core/cli.py handoff` 命令 |

2. **第二层：已启用插件安全闸门（内存 `pre_tool_filter` 预筛，未命中 0 加载跳过）**：
   - 例如 `builtin.git-safety-gate`（< 2ms 拦截 `git push --force/-f`、`git reset --hard` 与写 `.env`）与 `builtin.protected-device-guard`（仅在命中 `adb|hdc|idevice*|fastboot|ssh|scp` 时才加载校验）；
   - **分级熔断保护**：普通 `fail_open` 插件连续报错 3 次自动熔断 10 分钟（指数退避至 60 分钟），并在面板顶栏亮起熔断提醒；高敏 `fail_closed` 闸门（如 `protected-device-guard`）**永不自动熔断放行**，遇错直接拦截并输出 `python3 core/cli.py plugin disable <id>` 逃生命令。

### 活跃 `UNIQUE(ext_ref)` 事务防撞单与 `intake` / `handoff`

在数据库 `tasks` 表上，内核内置了部分唯一索引 `UNIQUE(ext_ref) WHERE status = 'active' AND ext_ref IS NOT NULL AND ext_ref != ''`。无论是手动执行 `core/cli.py intake`，还是 `github-intake` 插件经 `effects.intake` 同步外部工单，并发写入同一单号都只放行一次：

```bash
# 外部工单 / CI 统一入口（幂等入库 + 自动路由 + 防撞单）
python3 core/cli.py intake \
  --ext-ref "#1042" \
  --title "修复大文件转存超限提示" \
  --cwd /workspace/frontend-app

# 跨大管家显式移交活跃外部单号（单事务原子转交 + 写审计日志）
python3 core/cli.py handoff \
  --ext-ref "#1042" \
  --from frontend \
  --to backend \
  --note "核查确认根因在后端鉴权接口"
```

### 按需一键换班（Antigravity）

当你想给当前大管家换一个全新干净窗口时，可直接要求「换个新窗口接班」，大管家会通过 `conversations` skill 创建新会话（标题含 `🐱 <name>`，初始 prompt `/dev-lead <name>`）并将旧会话归档。

## 渐进式职责名录与零 Token 自动路由

随着大管家实例变多，如何不用记名字、又不浪费 Token 就能进对窗口？`dev-lead` 保留了三层渐进式披露机制（**L1 轻索引路由 → L2 单行名录防串台 → L3 单实例完整加载**）：

### 维护职责名片

在初始化或首轮通过对话告知大管家职责边界（内核通过 `core/cli.py instance upsert` 存入 `dev-lead.db`，并自动投影到 `state.md` 顶部）：

```bash
python3 core/cli.py instance upsert \
  --name auth-lead \
  --scope "负责登录鉴权、OAuth 回调与 Token 刷新链路的 Bug 排查与改造" \
  --repo /workspace/auth-service,/workspace/api-gateway \
  --keyword "oauth,401,token,登录,鉴权"
```

### 零 Token 确定性路由打分

当你在未绑定会话中输入 `/dev-lead` 或 `/dev-lead 排查登录 401 报错` 时，Hook 直接调用 `core/router.py` 按确定性权重匹配候选大管家并输出 `[渐进式路由推荐]`，零大模型开销：

| 命中维度 | 分值 | 说明 |
|---|---|---|
| 当前目录 `cwd` 命中 `适用仓库` | `+50` | 精确匹配仓库根目录或其任意子目录 |
| 任务描述命中实例名 | `+25` | 大小写不敏感词边界匹配 |
| 任务描述命中 `关键词` | `+20` / 项 | 每命中一个不重复关键词累加 |
| 任务描述命中 `负责范围` 词片 | `+10` / 项 | 自动提取中英文有效词片（排除停用词与已命中项，最多计 3 项） |

活跃大管家恢复时，Hook 只在锚点中附带其他大管家的 1 行极简名录（每个约 20–30 tokens）；若需求明显属于其他大管家，当前大管家直接建议转交 `/dev-lead <目标名>`。

## 总管模式（`--role meta`：L1 → L2 → L3 分工）

当你要推动横跨多个仓库、多个领域团队的大需求时，可以启用 **总管模式（Meta-Lead）**，形成清晰的三层协作架构：

- **L1 总管（`role: meta`）**：统筹跨领域需求拆解、依赖编排、全局健康监控与最终收口。
- **L2 领域大管家（`role: lead`）**：各自守住对应仓库/模块的领域边界，承接总管派单、拍板对齐与验收。
- **L3 执行子代理**：真正查源码、写代码、跑验证并产出双文件报告。

### 启用总管

在空白会话中执行：

```text
/dev-lead --role meta director
```

总管实例在恢复锚点中会自动获得 `[总管全局名录（L1 渐进式注册表）]`，直接看到每个领域大管家的职责、仓库、当前活跃 Harness，以及 `待拍板 / 在途 / 告警` 计数。`PreToolUse` 硬闸门同步限制总管只能只读其他大管家的 `reports/*.summary.md`，禁止通读对方完整 `state.md` 或修改对方目录。

### 跨大管家原子派单（MCP / CLI 统一唤醒）

总管拆单后，优先调 MCP `devlead_task_dispatch` 或内核 CLI 向目标领域大管家派单：

```bash
python3 core/cli.py dispatch \
  --from director \
  --to auth-lead \
  --title "修复 OAuth 回调超时并补齐单测" \
  --code T12 \
  --depends-on T11 \
  --ext-ref "#1088"
```

- 该命令与 `handoff`、MCP `devlead_task_dispatch` 共用单一内核（`runtime/message_center/task_dispatch.py`）：在宿主会话存在时强制校验调用方身份（防伪造 `--from`），在单事务内完成 `ext_ref` 防撞单、写入 `tasks`、`events` 审计与 `state.md` 投影，并统一通过消息中心投递（不再双写旧 `inbox`，杜绝重复派单）。
- 优先经本地 UDS `dev-lead.sock` 触发常驻 `dev-lead-service` 立即主动唤醒在线的 Antigravity / Claude Code / Codex 目标会话（返回 `messageId` / `requestId` / `deliveryState` / `wokeTarget`）；若常驻服务离线或目标为 Cursor（`PASSIVE_RECEIVE_ONLY`），则原子落入 `mc_deliveries(state='queued')`，目标会话在下次触发 Hook 时经 `hooks/mc_passive_drain.py` 条件 CAS 原子拾取并签发一次性 `replyToken`（可直调 `devlead_message_reply` / `comm reply` 正式回复）。
- 支持多次传入 `--depends-on` 或逗号分隔声明前置任务依赖，纯离线单测可传 `--no-wake` 跳过主动唤醒。

## 防丢任务对账、Watchdog 5 态与 `after:` 依赖

并行任务多了最怕两件事：子代理已经做完写好简报却忘了核收结果，或者某个子代理悄悄卡死半小时没人发现。唯一的 `runtime/watchdog.py` 引擎同时驱动 **Hook 强制三方对账** 与 **面板 Watchdog 5 态雷达**，前后端口径 100% 一致。

### Hook 强制三方对账与插件只读告警

在压缩恢复、换窗接管、长时间静默后唤醒，或磁盘新落盘简报时，Hook 会自动比对 SQLite 活跃任务、磁盘 `reports/*.summary.md` 与任务耗时，同时通过纯 SQL 只读检查未过期的 `plugin_ui_state` 告警（如巡检发现滞留 PR 或大文件预警，按更新时间去重，零网络阻塞）：

- 发现简报已落盘或任务超时疑似停滞，立即在上下文顶部注入 `[任务对账告警]` 或 `[dev-lead 任务结果待验收]`；
- 强制要求大管家**先只读 ≤ 8 行简报核收结论、更新内核任务状态，并用 `manage_subagents(list)` 核查疑似停滞子代理的真实状态**，闭环后才能派发新活。

### Watchdog 5 态健康评估

面板与对账引擎将每条活跃任务实时评估为五种状态（优先级自上而下）：

| 状态标识 | 面板徽章 | 判定条件 | 建议动作 |
|---|---|---|---|
| `ready_to_collect` | **待验收**（附「看简报」按钮） | 对应的 `reports/*.summary.md` 已在磁盘落盘，但任务仍处于 `active` 状态 | 立即核收简报并完成或清理任务（触发告警） |
| `blocked` | **等 T1, T2**（或「等待前置」） | 任务标注了前置依赖，且至少一个前置 ID 仍在活跃任务或待拍板中 | 等待前置完成，不误报停滞 |
| `next_ready` | **可启动** | 已标注前置依赖、全部前置均已清零，且该任务尚未派发执行者（无 `agent_id` 或处于 `queued` 排期中） | 可以立即派发子代理启动 |
| `stalled` | **疑似停滞 · 时长** | 无就绪简报、未被前置阻塞，且耗时 ≥ 停滞阈值（默认 **25 分钟**，可通过 `DEV_LEAD_STALL_MINUTES` 调整） | 检查子代理是否在线、空闲或卡死（触发告警） |
| `active` | （无额外告警标） | 进行中且耗时未超阈值 | 保持静默，等待异步回调 |

> **耗时基准、失败换思路与依赖语法**：
> - **耗时计算**：优先读取任务的 `started_at_ms`（对应投影中的 `` `started:YYYY-MM-DD HH:MM` ``）；未显式指定时回退任务创建时间或实例更新时间。
> - **连续失败换思路（`pivotRecommended`）**：`runtime/watchdog.py` 检查最新 `task_runs.consecutive_errors`，连续失败 `< 2` 次保持静默零噪音；`>= 2` 次时在任务健康输出附带 `"pivotRecommended": true` 与人话换思路提示，`>= 3` 次明确提醒先列出已排除路径再续派。
> - **前置依赖**：创建或更新任务时通过 `--depends-on T1,T2` 声明依赖（支持 `T#`、`T#-#`、`P#`、`D#` 与决策短 ID），前置一旦结单，后续任务会自动从「等待前置」切为「可启动」。
> - **孤立简报**：最近 24 小时内落盘但未关联到在途任务的简报仅作为参考信息统计，不会误触发告警。
