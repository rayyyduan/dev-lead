# 常见问题与排障速查

> 覆盖压缩与换窗恢复、`PreToolUse` 四类硬闸门拦截处理、在非 Antigravity 客户端使用面板与拍板、只读 `state.md` 与可手改 `preferences.md` 的区分、老版本无损迁移，以及安全升级与彻底卸载的直接可执行排查方案。

## 1. 压缩或换新窗口后，怎么无损恢复大管家？

**场景**：触发 `/compact`、上下文自动压缩，或者重开了一个全新的对话窗口，想接着管原来的任务。

**直接操作**：

- **同窗口压缩后**：无需重建。Antigravity 下一轮 `PreInvocation` 以及 Claude Code / Codex 的 `SessionStart[compact]` 会自动识别压缩检查点，从 `SKILL.md` 和 `dev-lead.db`（连同只读投影 `state.md`）注入恢复锚点与近期简报列表；也可以直接发一句 `/compact /dev-lead` 或 `/dev-lead` 立即原地恢复。
- **新开空白窗口接管**：直接发送带实例名的命令：
  ```text
  /dev-lead daily-bugs
  ```
  如果忘记了具体实例名，只发 `/dev-lead`（或 `/dev-lead <任务描述>`），Hook 会按目录和关键词零 Token 展示 `[渐进式路由推荐]` 与已有实例列表，选定后即可接管。
- **恢复后的对账核实**：恢复后大管家会自动先核收磁盘 `reports/*.summary.md` 里已经落盘但还没收菜的简报，并用 `manage_subagents(list)` 检查在途子代理在线状态，确保不丢单。

## 2. 遇到 `PreToolUse` 硬闸门拦截怎么办？（四类规则速查）

v0.5.0 通过 `core/gate.py` 在工具执行前同步拦截 4 类越界行为，每次拦截都会给出明确原因和直接可执行的修复方式：

1. **旧窗口归属失效（`owner_mismatch`）**：
   - 原因：另一个窗口或另一个客户端已经用 `/dev-lead <实例名>` 接管了这个实例，更新了 `dev-lead.db` 中的归属会话。
   - 解法：如果本就打算在新窗口干活，直接关闭旧窗口；如果确定把控制权夺回当前窗口，在当前窗口发一句 `/dev-lead <实例名>` 即可重新接管。
   - 查看当前归属：`python3 core/cli.py instance get-owner --name <实例名>`。
2. **禁止直接修改 `state.md` 或 `dev-lead.db`（`readonly_projection`）**：
   - 原因：`<实例名>/state.md` 是 SQLite 内核的单向只读投影文件，直接改文件会被下次事务覆盖，且容易改坏格式。
   - 解法：在对话里让大管家执行，或在终端用 `python3 core/cli.py task|decision|instance ...` 写入（提交后自动刷新 `state.md` 并推送面板更新）。
3. **跨大管家越界读写（`cross_lead_boundary`）**：
   - 原因：当前会话绑定了大管家 A，却试图读写 `~/.local/share/dev-lead/B/`（`preferences.md` 始终允许；总管 `role=meta` 仅允许只读其他大管家的 `reports/*.summary.md`）。
   - 解法：需要跨管家协作时改用 `python3 core/cli.py dispatch`（总管派单）或 `handoff`（移交单号），或新开窗口切到目标大管家。
4. **外部单号活跃防撞单（`ext_ref_collision`）**：
   - 原因：你派发或操作的单号（例如 `#1042`）正由另一位大管家活跃处理。
   - 解法：如果确认需要转交当前大管家接手，直接执行拦截提示中返回的命令：
     ```bash
     python3 core/cli.py handoff --ext-ref "#1042" --from <原大管家> --to <当前大管家> --note "接手原因"
     ```

## 3. 在 Claude Code / Codex / Cursor 下怎么用决策面板和拍板？

**场景**：不在 Antigravity Desktop 环境，想照常使用可视化决策面板看证据、点选项并把拍板结果送回大管家。

**直接操作**：

1. **确认该端 Hook 与 Skill 已注册**：
   ```bash
   ./install.sh --harness auto
   # 或按需显式指定
   ./install.sh --harness claude,codex,cursor
   ```
2. **启动独立浏览器决策面板**：
   ```bash
   # 前台启动并打开浏览器
   ./scripts/dev-lead-panel.sh --open

   # 或后台启动并打开浏览器
   ./scripts/dev-lead-panel.sh --background --open
   ```
   需要停止后台面板时运行：
   ```bash
   kill "$(cat ~/.local/share/dev-lead/.panel-standalone.pid)"
   ```
3. **在面板拍板并让大管家消费**：
   - 在浏览器里点击「直接发」或发送决定后，默认原子写入 `dev-lead.db` 的 `inbox` 表，面板右上角「等待大管家消化」徽章会标为「待下轮消费」。
   - 切回 Claude Code / Codex / Cursor 会话发一句消息（例如「继续」），该端 Hook 会自动排空 `inbox` 并注入 `[dev-lead 面板待执行拍板]`，大管家结单后内核推进 `.rev`，面板收到 SSE `state_changed` 自动核销。
4. **（可选）启用 Claude / Codex 非阻塞 CLI 唤醒**：启动面板前设置 `DEV_LEAD_CLAUDE_CLI_DISPATCH=1` 或 `DEV_LEAD_CODEX_CLI_DISPATCH=1`，面板写入 SQLite `inbox` 后会以 `detached + unref()` 非阻塞方式唤醒目标会话，绝不卡死面板接口，也绝不丢单。
5. **某条拍板长时间卡在「等待大管家消化」**：点面板顶栏右上角脉冲徽章 → 点击对应条目的「**放回队列**」，即可立即释放并记入 SQLite 审计日志。

## 4. 可以直接手动修改 `preferences.md` 或 `state.md` 吗？

**两者定位不同，记住一句话即可：`preferences.md` 随时可以手改，`state.md` 仅供只读速览、改状态请走对话、面板或 `core/cli.py`。**

- **`preferences.md`（纯 Markdown，可自由手改）**：打开 `~/.local/share/dev-lead/preferences.md` 修改沟通口径、回复风格、自动更新策略或受保护设备红线并保存，活跃大管家下一轮 Hook 会通过 SHA-256 哈希自动同步，面板也会立即感知。
- **`<实例名>/state.md`（单向只读投影，禁止手改）**：文件首行带有 `<!-- dev-lead:projection:readonly -->` 标记，由 `~/.local/share/dev-lead/dev-lead.db` 每次事务提交后自动生成。手改会被 `PreToolUse` 拦截，且会被下次内核写入覆盖。如需在命令行直接修改实例、任务或待拍板，请使用统一写入口：
  ```bash
  # 更新实例职责与关键词
  python3 core/cli.py instance upsert --name frontend --scope "负责前端决策工作台" --keyword "ui,css,panel"

  # 新增或结单一条进行中任务
  python3 core/cli.py task create --lead frontend --code T19 --title "排查移动端滚动" --ext-ref "#2088"
  python3 core/cli.py task complete --task-id <task-id>

  # 结单一条待拍板
  python3 core/cli.py decision resolve --lead frontend --decision-id P1 --option "修复并重发 PR"
  ```
- **不要直接用外部工具手改 `dev-lead.db` 或 `.rev`**：统一通过 `core/cli.py`、面板或大管家对话操作，才能保证事务完整性、只读 `state.md` 同步与面板实时刷新。

## 5. 面板打不开、无法预览本地文件，或界面还是旧版本怎么办？

- **找不到面板地址或独立面板启动异常**：
  ```bash
  # 查看当前运行的本机带 Token 地址
  cat ~/.local/share/dev-lead/.panel-url

  # 查看后台启动日志
  tail -n 30 ~/.local/share/dev-lead/.panel-standalone.log
  ```
  如进程已退出，直接重新执行 `./scripts/dev-lead-panel.sh --open`。
- **提示「无法加载文件」或证据预览失败**：面板 `/api/file` 严格执行只读白名单校验，仅放行实例 `reports/` 下的文件以及内核待拍板记录显式引用的真实存在文件（且禁止符号链接逃逸到白名单外）。请确认路径拼写正确且文件已经生成。
- **拉取新代码后 Antigravity 侧栏仍是旧界面**：默认复制安装模式下，更新仓库代码后需同步插件副本，执行：
  ```bash
  ./update.sh --force-sync
  ```
  然后重新打开侧栏面板；如果你经常修改本仓库代码，建议改用 `./install.sh --link-plugin` 软链安装。

## 6. 执行 `./update.sh` 被跳过（`skipped_dirty` / `skipped_branch` / `skipped_diverged`）怎么办？

这是更新器的安全护栏在保护你的本地代码，绝不会强拉或覆盖未提交修改。按状态码处理即可：

| 返回状态 | 原因 | 解决方法 |
|---|---|---|
| `skipped_dirty` | 仓库工作区有未提交改动 | 运行 `git status` 检查，提交或 `git stash` 后再执行 `./update.sh`；若只想同步本地已有代码到插件目录，直接跑 `./update.sh --force-sync` |
| `skipped_branch` | 当前不在允许自动更新的主分支（默认 `main`/`master`） | 切回主分支（`git checkout main`）后再更新，或临时显式指定 `DEV_LEAD_UPDATE_BRANCH=<分支名> ./update.sh` |
| `skipped_diverged` | 本地分支与远程分叉，无法 `merge --ff-only` | 手动运行 `git fetch origin`，按需 `git rebase` 或解决冲突后再同步 |
| `offline` | 无法访问 Git 远程仓库 | 检查网络或远程权限；离线时仍可用 `./update.sh --force-sync` 同步本地插件副本 |

## 7. 如何从 v0.4.0 无损升级，或安全卸载 `dev-lead`？

### 安全升级与老数据自动迁移

```bash
cd /path/to/dev-lead

# 1. 先只读确认远程新版本与状态
./update.sh --check

# 2. 执行安全快进更新并自动按原选项同步所有已装组件
./update.sh

# 3.（可选）立即手动触发一次幂等无损迁移（不跑也没关系，下次 Hook/面板启动会自动迁移）
python3 core/cli.py migrate
```

从 v0.4.0 升级到 v0.5.0 时，`core/migration.py` 会将原有散落的 `state.md`、`.owner`、`.owner.json`、`.snooze.json`、`.pending-ack.json`、`inbox.jsonl`、`events.jsonl` 与 `.sessions/*` 无损导入 `dev-lead.db`，**原始文件一律完整保留不删除**，重复运行幂等安全。

### 标准卸载（完整保留历史状态数据）

```bash
cd /path/to/dev-lead
./uninstall.sh
```

`uninstall.sh` 只会移除：
- `~/.agents/skills/dev-lead` 及各客户端 `skills/dev-lead` 软链；
- Antigravity、Claude Code、Codex、Cursor 配置文件中属于 `dev-lead` 的 Hook 条目（**完整保留**你原有的其他 Hook 与配置）；
- `~/.gemini/config/plugins/dev-lead-panel/` Sidecar 插件。

你的 `dev-lead.db`、`preferences.md`、只读 `state.md` 与所有历史简报（`~/.local/share/dev-lead/`）都会被**完整保留**。

### 彻底清理所有本地数据（不可恢复）

如果确认不再需要任何历史状态、数据库和报告，在执行 `./uninstall.sh` 之后继续执行：

```bash
# 1. 若独立面板仍在后台运行，先停止服务
[ -f ~/.local/share/dev-lead/.panel-standalone.pid ] && kill "$(cat ~/.local/share/dev-lead/.panel-standalone.pid)" 2>/dev/null || true

# 2. 删除本地全部状态数据（请先确认无需备份）
rm -rf ~/.local/share/dev-lead

# 3. 按需删除本地克隆的 dev-lead 仓库目录
```
