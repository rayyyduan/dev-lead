# 常见问题与排障速查

> 覆盖压缩与换窗恢复、旧窗口被接管拦截、在非 Antigravity 客户端使用面板与拍板、手动编辑 `state.md`，以及安全升级与彻底卸载的直接可执行排查方案。

## 1. 压缩或换新窗口后，怎么无损恢复大管家？

**场景**：触发 `/compact`、上下文自动压缩，或者重开了一个全新的对话窗口，想接着管原来的任务。

**直接操作**：

- **同窗口压缩后**：无需重建。Antigravity 下一轮 `PreInvocation` 以及 Claude Code / Codex 的 `SessionStart[compact]` 会自动识别压缩检查点，从 `SKILL.md` 和 `state.md` 注入恢复锚点与近期简报列表；也可以直接发一句 `/compact /dev-lead` 或 `/dev-lead` 立即原地恢复。
- **新开空白窗口接管**：直接发送带实例名的命令：
  ```text
  /dev-lead daily-bugs
  ```
  如果忘记了具体实例名，只发 `/dev-lead`（或 `/dev-lead <任务描述>`），Hook 会按目录和关键词展示 `[渐进式路由推荐]` 与已有实例列表，选定后即可接管。
- **恢复后的对账核实**：恢复后大管家会自动先核收磁盘 `reports/*.summary.md` 里已经落盘但还没收菜的简报，并用 `manage_subagents(list)` 检查在途子代理在线状态，确保不丢单。

## 2. 旧窗口提示「实例已由新会话接管，已拦截工具调用」怎么办？

**原因**：另一个窗口或其他 AI 客户端已经通过 `/dev-lead <实例名>` 接管了这个实例，更新了 `~/.local/share/dev-lead/<实例名>/.owner` 和 `.owner.json`。为了防止两个窗口同时改写同一份 `state.md` 导致状态丢失，旧窗口的 `PreToolUse` / `preToolUse` Hook 会主动拦截一切工具调用。

**直接操作**：

- **如果你本来就打算在新窗口继续**：直接关闭或归档旧窗口即可，无需任何修复。
- **如果你想把控制权夺回当前窗口**：在当前窗口直接发送：
  ```text
  /dev-lead <实例名>
  ```
  Hook 会把归属锁重新切回当前会话（之前的另一个窗口随后会被自动锁定）。
- **查看当前归属哪个客户端和会话**：
  ```bash
  cat ~/.local/share/dev-lead/<实例名>/.owner.json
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
   - 在浏览器里点击「直接发」或发送决定后，默认会原子追加到 `~/.local/share/dev-lead/<实例名>/inbox.jsonl`，面板右上角「等待大管家消化」徽章会标为「待下轮消费」。
   - 切回 Claude Code / Codex / Cursor 会话发一句消息（例如「继续」），该端 Hook 会自动排空 `inbox.jsonl` 并注入 `[dev-lead 面板待执行拍板]`，大管家执行完并从 `state.md` 删除该条后，面板会自动核销。
4. **（可选）启用 Claude / Codex CLI 自动投递**：启动面板前设置 `DEV_LEAD_CLAUDE_CLI_DISPATCH=1` 或 `DEV_LEAD_CODEX_CLI_DISPATCH=1`，面板会优先尝试 `claude --resume` / `codex exec resume` 投递；若失败仍会自动无缝降级写入 `inbox.jsonl`，绝不丢单。
5. **某条拍板长时间卡在「等待大管家消化」**：点面板顶栏右上角脉冲徽章 → 点击对应条目的「**放回队列**」，即可把该条重新放回待拍板列表。

## 4. 可以直接手动修改 `state.md` 或 `preferences.md` 吗？

**可以。** 所有活状态与全局偏好都是纯 Markdown 文件，你可以随时用编辑器手改，面板与 Hook 都会自动感知：

- 修改 `~/.local/share/dev-lead/preferences.md` 保存后，所有活跃大管家下一轮自动同步新偏好。
- 修改 `~/.local/share/dev-lead/<实例名>/state.md` 保存后，面板通过 200ms 防抖文件监听实时推送 SSE 刷新界面。

**手改 `state.md` 不踩坑的三条建议**：

1. **保留 4 个标准二级标题**：`## 环境与监听`、`## 待拍板`、`## 进行中`、`## 关键决策`。如果某块已清空，放一行 `- （无）` 即可。
2. **手加或手改 `## 待拍板` 时按「一事一条」写**：
   ```markdown
   - **P2 · 是否开启灰度开关？** `since:2026-12-25 14:00`
     - 背景：已通过全量单测，放量前确认灰度比例。
     - 证据：[详报](reports/T8-1.md)
     - 选项：★ 先放 10% 灰度 | 暂缓上线
   ```
3. **手改 `## 进行中` 时保留任务号、时间与依赖标记**：如 `` `started:2026-12-25 14:00` ``、`` `after:T7` ``、`` `reports/T8-1.summary.md` ``，这样 Watchdog 能精准计算停滞时长并自动识别前置解除。

> 不要手动去改 `.snooze.json`、`.pending-ack.json`、`registry.json` 或 `events.jsonl`：`registry.json` 是纯派生缓存，删除后下轮会自动重建；`events.jsonl` 是不可变审计日志。

## 5. 面板打不开、无法预览本地文件，或界面还是旧版本怎么办？

- **找不到面板地址或独立面板启动异常**：
  ```bash
  # 查看当前运行的本机带 Token 地址
  cat ~/.local/share/dev-lead/.panel-url

  # 查看后台启动日志
  tail -n 30 ~/.local/share/dev-lead/.panel-standalone.log
  ```
  如进程已退出，直接重新执行 `./scripts/dev-lead-panel.sh --open`。
- **提示「无法加载文件」或证据预览失败**：面板 `/api/file` 严格执行只读白名单校验，仅放行实例 `reports/` 下的文件以及当前 `## 待拍板` 显式链接到的真实存在文件（且禁止符号链接逃逸到白名单外）。请检查 `state.md` 里的路径是否拼写正确、文件是否已生成。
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

## 7. 如何安全升级或彻底卸载 `dev-lead`？

### 安全升级

```bash
cd /path/to/dev-lead

# 1. 先只读确认远程新版本与状态
./update.sh --check

# 2. 执行安全快进更新并自动按原选项同步所有已装组件
./update.sh
```

升级过程不会触碰 `~/.local/share/dev-lead/` 下的任何 `state.md`、`preferences.md`、简报或审计日志。

### 标准卸载（完整保留历史状态数据）

```bash
cd /path/to/dev-lead
./uninstall.sh
```

`uninstall.sh` 只会移除：
- `~/.agents/skills/dev-lead` 及各客户端 `skills/dev-lead` 软链；
- Antigravity、Claude Code、Codex、Cursor 配置文件中属于 `dev-lead` 的 Hook 条目（**完整保留**你原有的其他 Hook 与配置）；
- `~/.gemini/config/plugins/dev-lead-panel/` Sidecar 插件。

你的所有业务状态与历史简报（`~/.local/share/dev-lead/`）都会被**完整保留**。

### 彻底清理所有本地数据（不可恢复）

如果确认不再需要任何历史状态、报告和审计记录，在执行 `./uninstall.sh` 之后继续执行：

```bash
# 1. 若独立面板仍在后台运行，先停止服务
[ -f ~/.local/share/dev-lead/.panel-standalone.pid ] && kill "$(cat ~/.local/share/dev-lead/.panel-standalone.pid)" 2>/dev/null || true

# 2. 删除本地全部状态数据（请先确认无需备份）
rm -rf ~/.local/share/dev-lead

# 3. 按需删除本地克隆的 dev-lead 仓库目录
```
