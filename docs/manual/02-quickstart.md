# 安装与快速上手

> 用一条安装命令接入你正在使用的 AI 研发客户端，在 5 分钟内跑通首个大管家实例的初始化、任务派发、内置插件体检与简报验收。

## 前置要求

- **操作系统**：macOS 或 Linux。
- **Python 3.12+**：SQLite WAL 微内核（`core/`）、运行时与插件宿主（`runtime/`）、13 个内置插件（含 3 个云端同步后端）、生命周期 Hook、`install.sh`、`update.sh`、`uninstall.sh` 与工程校验器均只依赖 Python 标准库（含内置 `sqlite3` 与 `urllib.request`），无需安装任何第三方 `pip` 包。
- **Node.js 20+**：用于运行极薄决策面板网关（零 `npm` 依赖）。若仅在 Antigravity Desktop 中以侧栏 Sidecar 运行，会自动复用宿主内置 Node；脱离桌面端使用独立浏览器面板时需本机具备 `node`。
- **Git**：用于克隆仓库以及通过 `./update.sh` 执行安全快进更新。
- **AI 研发客户端（Harness）**：Antigravity、Claude Code、Codex、Cursor 或你自定义的客户端插件。

## 一键安装

克隆仓库并运行幂等安装脚本：

```bash
git clone https://github.com/rayyyduan/dev-lead.git
cd dev-lead
./install.sh
```

`./install.sh` 由插件清单驱动（读取 `plugins/builtin/harness-*/` 及用户层 `$DEV_LEAD_HOME/plugins/` 的 `dev-lead-plugin.json`）：直接运行 `./install.sh` 等价于 `./install.sh --harness auto`，会始终安装 Antigravity 配置与规范 Skill（`~/.agents/skills/dev-lead`），同时自动检测本机已存在的 `~/.claude`、`~/.cursor`、`~/.codex`（若 `~/.codebuddy` 存在也会软链 Skill）以及已安装的自定义客户端插件，无损注册各端 Hook，绝不覆盖你原有的其他配置。

> **日常安全更新**：后续拉取更新只需在仓库根目录运行 `./update.sh`，脚本会在受控干净分支上快进拉取、同步已装组件并自动运行 `plugin sync` 刷新插件索引；未配置云同步时全程零网络开销。

### 按客户端指定安装选项

如果只需要接入特定客户端，或希望为所有受支持客户端预先配好环境，可传入以下参数：

```bash
# 默认自动检测（Antigravity + 本机已存在的 Claude / Cursor / Codex 及用户自定义客户端插件）
./install.sh --harness auto

# 仅安装指定客户端（逗号分隔；支持清单声明的别名如 agy、claude-code、openai-codex）
./install.sh --harness claude
./install.sh --harness claude,cursor,codex

# 显式安装全部已发现的受支持 Harness
./install.sh --harness all

# 强制为所有受支持客户端（含 ~/.codebuddy Skill 软链）创建配置，即使目录尚未存在
./install.sh --all-clients

# 以符号链接方式安装 Antigravity Sidecar 插件（适合修改本仓库代码实时调试）
./install.sh --link-plugin

# 编译并注册 Go 原生同步 Hook（配合 ./scripts/dev-lead-service.sh start 实现 <=10ms 热路径）
./install.sh --native-hook

# 如需跳过自动写入各客户端 MCP 配置（默认无损仅管理 mcpServers["dev-lead"]）
./install.sh --no-mcp
```

> 默认情况下，Antigravity Sidecar 插件采用**复制安装**到 `~/.gemini/config/plugins/dev-lead-panel/`。后续拉取新代码后，执行 `./update.sh`、`./update.sh --force-sync` 或重跑 `./install.sh` 即可同步副本并自动刷新插件索引；本地开发者可直接使用 `--link-plugin`。

### 安装落点一览

| 组件 | 默认安装位置 | 写入方式 |
|---|---|---|
| 规范 Skill | `~/.agents/skills/dev-lead`（并按选定/检测结果软链至 `~/.claude`、`~/.cursor`、`~/.codex`、`~/.codebuddy` 的 `skills/dev-lead`） | 软链至仓库 `skills/dev-lead` |
| Antigravity Hook & MCP | `~/.gemini/config/hooks.json` + `~/.gemini/config/mcp_config.json` | 仅写入 `"dev-lead"` 键（Hook + `mcpServers["dev-lead"]`），原有机型与其他 MCP 服务器原封不动 |
| Claude Code Hook、MCP & Agents | `~/.claude/settings.json` + `~/.claude.json` + `~/.claude/agents/devlead_*.md` | 无损追加 Hook、仅管理 `mcpServers["dev-lead"]` 并软链 `devlead_{scout,worker,reviewer}.md`（卸载仅删 `devlead_*`） |
| Cursor Hook & MCP | `~/.cursor/hooks.json` + `~/.cursor/mcp.json` | 无损追加 Hook 并仅管理 `mcpServers["dev-lead"]` |
| Codex Hook | `~/.codex/hooks.json`（支持 `CODEX_HOME` 覆写） | 无损追加 `hooks` 数组（`UserPromptSubmit` / `SessionStart[compact]` / 仅匹配写/Shell/子代理工具的 `PreToolUse`，附 `--harness codex`；自动清理旧版 `"dev-lead"` 遗留键；交互端首次触发需确认信任 Hook，无头自动化 `codex exec` 可按需传 `--dangerously-bypass-hook-trust`） |
| Antigravity Sidecar 插件 | `~/.gemini/config/plugins/dev-lead-panel/` | 选择 Antigravity 时复制（或 `--link-plugin` 软链） |
| 安装元信息 | `~/.local/share/dev-lead/.install-meta.json` | 原子写入（`0600` 权限），供 `./update.sh` 与面板热更新复用 |

## 5 分钟实战流

安装完成后，打开你常用的 AI 客户端，按下面四步就能跑通第一个完整闭环。

### 第 1 步：对话式初始化或带短名启动首个大管家

- **零废话对话式建档（推荐）**：本机尚无实例时直接发 `/dev-lead`，Hook 会引导 Agent 按需读取 `skills/dev-lead/references/setup-guide.md`，静默探测当前 Git 仓库、分支、已装客户端与 `doctor` 状态，输出 **1 屏默认确认单**，回复 `OK` 一键完成建档。
- **直接带短名启动**：也可以在新对话里直接发送带短名的启动指令：

```text
/dev-lead daily-bugs
```

- 新建实例推荐使用简短英文 slug（如 `daily-bugs`、`payments`、`web-ui`）。
- 如果首次创建中文或非 ASCII 实例名，请使用 `/dev-lead --name 支付重构`（避免与自然语言任务描述混淆；实例创建完成后，后续可直接用 `/dev-lead 支付重构` 接管）。

这一轮无需手动建文件，Hook 会自动完成四件事：
1. 在 `~/.local/share/dev-lead/` 下初始化全局 `preferences.md`（若尚不存在）与 Schema v8 单一数据库 `dev-lead.db`（WAL 模式，`0600`）；
2. 在内核登记 `daily-bugs` 实例、锁定当前会话归属、创建 `daily-bugs/reports/`，并自动投影只读 `daily-bugs/state.md`；
3. 将当前会话绑定到 `daily-bugs` 实例；
4. 把全局偏好、实例状态与核心规则一次性注入上下文。

### 第 2 步：自动会话名牌就位

首次初始化或换窗接管时，Hook 会一次性引导把当前会话重命名为 `🐱 daily-bugs`（若你在实例中自定义了前缀 emoji，则跟随你的 emoji；使用 `minimal` 风格且无自定义前缀时命名为 `[dev-lead] daily-bugs`）。

- 在 **Antigravity** 中，大管家会顺手派一个轻量 `flash` 子代理调用 `conversations` skill 自动完成改名，并在内核确认 `renamed_for`。
- 在 **Claude Code / Codex / Cursor** 中，会按客户端能力给出改名提示（如 `/rename`），无改名能力则静默跳过。
- 改名确认后会记入 SQLite `session_bindings`，后续日常对话或 `/compact` 恢复不会反复打扰。

### 第 3 步：首轮补齐负责范围（并按需体检插件 / 开启云同步）

新创建的实例在负责范围与关键词处为占位状态。首轮直接告诉大管家这个实例的职责边界，例如：

```text
这个实例专门负责订单与支付模块的线上排障和日常小修，关键词记一下：订单、支付、退款、回调。
```

大管家会调用 `core/cli.py instance upsert` 将职责范围、适用仓库与关键词写入 `dev-lead.db`，并自动刷新只读 `state.md`。以后新开空白窗口，即使记不清实例名字，直接发 `/dev-lead 排查退款回调超时`，Hook 也能零 Token 精准推荐回到 `daily-bugs`。

如果你想顺手看看启动 `contextBill` Token 账单（~2,884 tok）、内置 13 个插件的就绪状态，或查看可用的云端状态同步后端，在终端跑几行即可（纯本地只读，零网络请求）：

```bash
python3 core/cli.py plugin sync
python3 core/cli.py doctor
python3 core/cli.py sync backends
```

> 若要在多台电脑之间同步大管家账本，可直接翻到第 3 章「多机云端状态同步」复制 GitHub / S3 / WebDAV 现成配置命令。

### 第 4 步：派发首单、拍板与简报验收

现在可以把真实研发任务直接交给大管家：

```text
排查一下大文件转存时为什么没有触发超限提示，先查清根因并给我处理建议，不要直接改代码。
```

接下来你会看到标准的 `dev-lead` 协作节奏：

1. **记账派单**：大管家通过 `core/cli.py task create` 把任务记入内核（带任务号如 `T1-1`、外部单号 `ext_ref`、子代理 ID、启动时间与预期简报路径），随即派只读子代理隔离查源码与日志。
2. **简报验收**：子代理把完整证据写入 `reports/T1-1.md`，再把 ≤ 8 行核心结论写入 `reports/T1-1.summary.md` 回传主对话。
3. **人话汇报与拍板**：大管家只读简报，用产品与用户视角一次性说明根因、影响和推荐方案；若需要你定夺，会按「一事一条」先调用 `core/cli.py decision create --opt "A*: ..."` 写入内核并自动分配 `P#` 编号（如 `P1`、`P2`），再在回复里带着该 `P#` 编号列出选项（不在异步汇报末尾顺嘴夹带未入账的小决策）。你可以直接在对话里回复，也可以打开决策面板边看证据边一键发送。

## 常用命令与入口速查表

### 对话内指令

| 指令 | 适用场景与行为 |
|---|---|
| `/dev-lead <slug>` | 启动或接管指定英文短名实例（如 `/dev-lead daily-bugs`） |
| `/dev-lead --name <中文名>` | 首次创建中文/非 ASCII 实例（如 `/dev-lead --name 支付重构`；已存在时可直接 `/dev-lead 支付重构`） |
| `/dev-lead --role meta <名称>` | 创建 L1 全局总管实例（如 `/dev-lead --role meta director`），统筹多个领域大管家 |
| `/dev-lead` | 当前会话已绑定时原地恢复；未绑定时按当前目录与 SQLite 内核零 Token 推荐或列出已有实例 |
| `/dev-lead <自然语言任务>` | 在未绑定会话中按当前目录与任务关键词自动匹配推荐最合适的领域大管家 |
| `/compact` 或 `/compact /dev-lead` | 压缩当前会话上下文，Hook 会在压缩后自动从磁盘接回完整大管家状态与规则 |

### 命令行工具、云同步、插件管理与决策面板入口

| 入口 / 命令 | 用途 |
|---|---|
| **Antigravity 侧边栏** | 侧边栏点 `+` 选择 **Dev Lead Panel**，或点击对话中的 `[Dev Lead](sidecar://dev-lead-panel/panel/)` |
| `./scripts/dev-lead-panel.sh --open` | 独立浏览器前台启动决策工作台并自动打开（适合 Claude Code / Cursor / Codex / 大屏） |
| `./scripts/dev-lead-panel.sh --background --open` | 后台启动独立决策面板并打开浏览器（PID 记录在 `~/.local/share/dev-lead/.panel-standalone.pid`） |
| `./scripts/dev-lead-panel.sh --port 4310 --print-url` | 指定 `127.0.0.1` 端口并仅打印带 Token 的就绪 URL |
| `./update.sh --check` / `./update.sh` / `./update.sh --force-sync` | 只读检查更新 / 安全快进更新 / 强制同步本地插件副本（成功后自动幂等执行 `plugin sync`） |
| `python3 core/cli.py sync backends \| status` | 零网络查看可用云同步后端（及环境变量就绪度）/ 纯本地查看当前同步状态与上次同步信息 |
| `python3 core/cli.py sync configure --backend <id> --set k=v` | 配置并激活同步后端（自动拦截明文凭据键；传 `--disable` 停用并清理面板同步卡） |
| `python3 core/cli.py sync probe \| pull \| push \| now` | 探测连通与风险 / 拉取合并 / CAS 冲突重试推送 / 双向一键同步（均支持 `--dry-run` 预览） |
| `python3 core/cli.py sync export --out <file>` / `import --in <file>` | 离线导出 `0600` 便携快照 JSON / 校验并确定性合并离线快照（支持 `--dry-run`） |
| `python3 core/cli.py plugin sync \| list \| doctor` | 同步发现三层插件 / 查看全部插件状态与兼容结果 / 一键全量体检并输出修复建议 |
| `python3 core/cli.py plugin enable \| disable <id>` | 启用或停用指定插件（停用立即清空其面板卡片，保留 KV 与游标） |
| `python3 core/cli.py plugin trust <id> --workspace <path>` | 显式信任工作区 `.dev-lead/plugins/` 下的可执行插件并锁定目录 SHA-256 指纹 |
| `python3 core/cli.py plugin install \| upgrade \| uninstall <...>` | 原子安装本地目录/`.zip` 插件、带权限校验与自动回滚升级、卸载（加 `--purge-data` 彻底清零隔离数据） |
| `python3 core/cli.py x <cmd> [args...]` | 执行已启用插件贡献的扩展子命令（如 `x github-sync`、`x health-patrol`、`x daily-brief`） |
| `python3 core/cli.py instance list` | 查看全部已注册大管家的职责、仓库、当前归属会话与 Harness（JSON 输出） |
| `python3 core/cli.py intake --ext-ref "<单号>" --title "<标题>" --cwd <路径>` | 外部工单/CI 幂等入库并自动路由防撞单 |
| `python3 core/cli.py handoff --ext-ref "<单号>" --from <原管家> --to <目标管家>` | 将活跃外部单号从原大管家显式事务移交至目标大管家 |
| `python3 core/cli.py dispatch --from <总管> --to <目标管家> --title "<任务>"` | 总管经消息中心向目标领域大管家原子派单并立即唤醒在线端（离线或 Cursor 由 `mc_passive_drain` 拾取；支持 `--task-id`、`--depends-on`、`--ext-ref`） |
| `./uninstall.sh` | 清单驱动干净移除全端 Hook、Skill 软链与侧栏插件，完整保留 `~/.local/share/dev-lead/` 历史数据与私有插件 |
