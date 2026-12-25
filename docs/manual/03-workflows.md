# 核心工作流与多管家协作

> 从单个任务的调查、隔离执行与简报收菜，到 SQLite WAL 单内核存储、`PreToolUse` 四类硬闸门、防撞单移交、总管三层分工与 Watchdog 5 态监控，完整掌握 `dev-lead` 的协作机制。

## 单实例完整生命周期

一个成熟的大管家实例会沿着五个清晰阶段循环运转，且每一步的状态变化都会**事件发生即写入内核**（绝不拖到压缩前补记）：

```text
接单记账 ──▶ 调查对齐（待拍板） ──▶ 子代理隔离执行 ──▶ ≤8 行简报收菜 ──▶ 交付清理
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
- **一事一条写待拍板**：架构或范围敏感的改动、需要你取舍的方案，按「一事一条」调用 `core/cli.py decision create` 记入内核并自动投影到只读 `state.md` 的 `## 待拍板`，绝不在异步汇报末尾顺手夹带无关小决策：

```markdown
## 待拍板
- **P1 · 修复大文件转存的超限提示，并重发 PR？** [#1042](https://example.com/issues/1042) `since:2026-12-24 19:15`
  - 背景：直传入口已有校验，转存入口漏校验会报错。仅改前端校验和提示，协议不变。
  - 证据：[录屏 0:18](/abs/path/demo.mp4) | [详报](reports/T3-1.md)
  - 选项：★ 修复并重发 PR | 暂不修改
```

- **永不自动淘汰**：待拍板条目不会因为时间久或数量多而被自动删除，只有在你拍板（通过对话或决策面板发来 `[拍板 ...]`）或明确作废后，由大管家执行 `core/cli.py decision resolve` 结单，并把结论与原因记入 `## 关键决策`，防止旧方案反复冒头。

### 3. 子代理隔离执行与模型分流

大管家调度子代理遵循三条硬规则：

- **同一调查优先续问，职责切换再新建**：围绕同一调查追问根因、补充证据、核对设计动机或评估影响范围，一律续问原子代理（如 Antigravity 的 `send_message`、Claude Code 的 `resume`、Codex 的 `send_input`），不设次数上限；只有在独立新任务、职责切换（只读调查转改码、开发转合入/解冲突）、独立复核或原代理不可用时才新建子代理。压缩或换窗后首次续问前，先通过 `manage_subagents(list)` 确认原代理仍在线。
- **按轻重独立选模型提速**：
  - 边界明确的轻量活（查状态/Issue/PR/CI、搜日志定位、按定稿改小配置/文档/单测、跑构建验证、代调外部 CLI）显式下放轻量模型（如 Antigravity `Model: "flash"`，Claude Code `haiku`），记为 `agent=<ID> [flash]`；
  - 根因深挖、改核心业务逻辑、架构方案、独立复核或解复杂冲突一律走主力模型（`inherit`），拿不准绝不降档；
  - `[flash]` 代理只承接同档轻量追问，一旦追问升级为深度排查或方案推理，立即另起主力模型代理并附上已有报告路径；主力模型代理改完代码则可直接续问顺手收尾（发 PR/MR、补评论、按评审小修）。
- **安全并行与资源隔离**：文件互不冲突的任务可隔离工作区并行推进；合并主干、同 worktree 写操作与测试设备使用保持串行受控，严禁触碰 `preferences.md` 中的受保护真机。

### 4. 简报收菜与诚实验证

- 每次派单的 prompt 都会约定双文件交付：子代理把完整分析、改动列表与验证证据写入 `~/.local/share/dev-lead/<name>/reports/<id>.md`，收尾前写入 **≤ 8 行**的 `reports/<id>.summary.md`（结论、根因/改动、影响、验证级别、详报路径），并且**只向主对话回传这份简报**。
- 验证级别必须诚实标注：`TEST_VERIFIED` 表示静态检查、单测或集成测试通过；`RUNTIME_VERIFIED` 表示已在真实运行态核验通过（涉及界面与交互改动必须提供录屏或浏览器实拍等真实运行证据）。

### 5. 交付清理与活状态瘦身

确认 PR/MR 合入、清理临时 worktree 并释放设备后，通过 `core/cli.py task complete` 结单，只读 `state.md` 投影会自动移除已完成任务，长期精炼在约 **500–1000 字**。后台监听项（如盯 CI 或盯新单）只记录目标与条件在实例监听列表中，不创建系统常驻守护进程，换窗时按需恢复。

## 本地活状态结构（`~/.local/share/dev-lead/`）

所有持久状态均保存在 `~/.local/share/dev-lead/`（可通过 `DEV_LEAD_HOME` 自定义）。核心结构化状态集中在单一 SQLite WAL 数据库中，敏感文件默认 `0600` 权限：

```text
~/.local/share/dev-lead/
├── dev-lead.db                 # SQLite WAL 单一内核（instances/tasks/decisions/inbox/events/session_bindings/meta_kv，0600）
├── .rev                        # 单文件变更信号（内核事务提交后原子递增，驱动面板 80ms 防抖推送 SSE）
├── preferences.md              # 全局长期偏好、回复风格、自动更新策略与红线（纯 Markdown，随时可手改）
├── .install-meta.json          # 安装来源仓库、Harness 与安装选项（0600）
├── .update-check.json          # 更新检查节流缓存（默认 12 小时节流，0600）
├── .panel-url                  # 决策面板运行期写入的带 Token 本机地址（0600）
└── <name>/
    ├── state.md                # 单向只读 Markdown 投影（含 <!-- dev-lead:projection:readonly --> 标记，禁止直接手改）
    └── reports/
        ├── <id>.md             # 子代理完整调查/验证报告（纯 Markdown，主对话禁读全文）
        └── <id>.summary.md     # ≤ 8 行简短结论（主对话只读此文件）
```

> 所有四个客户端（Antigravity、Claude Code、Codex、Cursor）的会话绑定均统一记录在 `dev-lead.db` 的 `session_bindings` 表中（Antigravity 仍兼容旧的 `<artifactDirectoryPath>/scratch/.dev-lead` 自动导入）；普通未绑定对话不会触发任何干扰。

## 多实例并行、`PreToolUse` 四类硬闸门与事务防撞单

### 什么时候开多个实例

不同代码库、长期独立专题（如大重构、性能专项）或独立 Bug 池，都建议拆成独立大管家实例（例如 `daily-bugs`、`auth-service`、`mobile-release`）。各实例的任务、待拍板、收件箱和 `reports/` 完全隔离，上下文永不串味。

### `PreToolUse` 四类运行时硬闸门（`core/gate.py`）

为了彻底杜绝靠 Prompt 祈祷维持纪律的漏洞，v0.5.0 激活了跨客户端 `PreToolUse` / `preToolUse` 硬闸门，在工具真正执行前同步检查四条红线，违规直接拒绝并返回可执行修正命令：

| 硬闸门规则 | 拦截场景 | 解法 |
|---|---|---|
| `owner_mismatch` | 当前会话绑定的实例已被新窗口或其他客户端接管，旧窗口试图写文件、执行命令或派单 | 在新窗口继续工作；若确定夺回控制权，在当前窗口发 `/dev-lead <实例名>` |
| `readonly_projection` | 工具试图直接修改 `dev-lead.db` 或由数据库托管的只读 `<name>/state.md` | 改用 `python3 core/cli.py task\|decision\|instance ...` 更新内核状态 |
| `cross_lead_boundary` | 绑定到实例 A 的会话试图读写 `~/.local/share/dev-lead/B/`（`preferences.md` 始终放行；总管 `role=meta` 仅允许只读其他大管家的 `reports/*.summary.md`） | 如需协作，使用 `core/cli.py dispatch` 派单或 `handoff` 移交，绝不越界读改 |
| `ext_ref_collision` | 派单或写操作命中了外部单号（如 `#1042`、`PROJ-123`），而该单号当前正由另一个大管家活跃持有 | 停止重复处理；若需接手，执行拦截提示中给出的 `core/cli.py handoff` 命令 |

### 活跃 `UNIQUE(ext_ref)` 事务防撞单与 `intake` / `handoff`

在数据库 `tasks` 表上，内核内置了部分唯一索引 `UNIQUE(ext_ref) WHERE status = 'active' AND ext_ref IS NOT NULL AND ext_ref != ''`。即使两个并发进程同时把同一个工单号塞给不同大管家，数据库事务也会只放行一次，其余请求自动幂等合并或拒绝：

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

### 跨大管家原子派单 CLI

总管拆单后，通过内核 CLI 向目标领域大管家投递任务：

```bash
python3 core/cli.py dispatch \
  --from director \
  --to auth-lead \
  --title "修复 OAuth 回调超时并补齐单测" \
  --task-id T12 \
  --depends-on T11 \
  --ext-ref "#1088"
```

- 该命令在 SQLite 事务内校验目标实例存在与 `ext_ref` 唯一性，原子写入目标大管家的 `inbox` 表（`source: "meta_dispatch"`）并追加 `meta_dispatched` 审计记录，同时推进 `.rev`。
- 支持多次传入 `--depends-on` 或逗号分隔声明前置任务依赖。
- 目标领域大管家在下一轮触发 Hook 时自动原子排空 `inbox` 并注入 `[dev-lead 总管派单]`，按自身边界写入任务并推进执行。

## 防丢任务对账、Watchdog 5 态与 `after:` 依赖

并行任务多了最怕两件事：子代理已经做完写好简报却忘了收菜，或者某个子代理悄悄卡死半小时没人发现。v0.5.0 用唯一的 `core/watchdog.py` 引擎同时驱动 **Hook 强制三方对账** 与 **面板 Watchdog 5 态雷达**，前后端口径 100% 一致。

### Hook 强制三方对账

在压缩恢复、换窗接管、长时间静默后唤醒，或磁盘新落盘简报时，Hook 会自动比对 SQLite 活跃任务、磁盘 `reports/*.summary.md` 与任务耗时：

- 发现简报已落盘或任务超时疑似停滞，立即在上下文顶部注入 `[任务对账告警]` 或 `[dev-lead 待收菜提醒]`；
- 强制要求大管家**先只读 ≤ 8 行简报核收结论、更新内核任务状态，并用 `manage_subagents(list)` 核查疑似停滞子代理的真实状态**，闭环后才能派发新活。

### Watchdog 5 态健康评估

面板与对账引擎将每条活跃任务实时评估为五种状态（优先级自上而下）：

| 状态标识 | 面板徽章 | 判定条件 | 建议动作 |
|---|---|---|---|
| `ready_to_collect` | **待收菜**（附「看简报」按钮） | 对应的 `reports/*.summary.md` 已在磁盘落盘，但任务仍处于 `active` 状态 | 立即核收简报并完成或清理任务（触发告警） |
| `blocked` | **等 T1, T2**（或「等待前置」） | 任务标注了前置依赖，且至少一个前置 ID 仍在活跃任务或待拍板中 | 等待前置完成，不误报停滞 |
| `next_ready` | **可启动** | 已标注前置依赖、全部前置均已清零，且该任务尚未派发执行者（无 `agent_id` 或处于 `queued` 排期中） | 可以立即派发子代理启动 |
| `stalled` | **疑似停滞 · 时长** | 无就绪简报、未被前置阻塞，且耗时 ≥ 停滞阈值（默认 **25 分钟**，可通过 `DEV_LEAD_STALL_MINUTES` 调整） | 检查子代理是否在线、空闲或卡死（触发告警） |
| `active` | （无额外告警标） | 进行中且耗时未超阈值 | 保持静默，等待异步回调 |

> **耗时基准与依赖语法**：
> - **耗时计算**：优先读取任务的 `started_at_ms`（对应投影中的 `` `started:YYYY-MM-DD HH:MM` ``）；未显式指定时回退任务创建时间或实例更新时间。
> - **前置依赖**：创建或更新任务时通过 `--depends-on T1,T2` 声明依赖（支持 `T#`、`T#-#`、`P#`、`D#` 与决策短 ID），前置一旦结单，后续任务会自动从「等待前置」切为「可启动」。
> - **孤立简报**：最近 24 小时内落盘但未关联到在途任务的简报仅作为参考信息统计，不会误触发告警。
