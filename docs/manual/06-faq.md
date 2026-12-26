# 常见问题与排障速查

> 覆盖压缩与换窗恢复、内核与插件 `PreToolUse` 硬闸门拦截、插件 `untrusted`/熔断/卸载排障、云端状态同步报错与冲突恢复、非 Antigravity 端拍板、只读 `state.md` 与 `preferences.md` 区分、热备回滚与彻底卸载的直接可执行排查方案。

## 1. 压缩或换新窗口后，怎么无损恢复大管家？

**场景**：触发 `/compact`、上下文自动压缩，或者重开了一个全新的对话窗口，想接着管原来的任务。

**直接操作**：

- **同窗口压缩后**：无需重建。Antigravity 下一轮 `PreInvocation` 以及 Claude Code / Codex 的 `SessionStart[compact]` 会自动识别压缩检查点，从 `SKILL.md` 和 `dev-lead.db`（连同只读投影 `state.md`）注入恢复锚点与近期简报列表；也可以直接发一句 `/compact /dev-lead` 或 `/dev-lead` 立即原地恢复。
- **新开空白窗口接管**：直接发送带实例名的命令：
  ```text
  /dev-lead daily-bugs
  ```
  如果忘记了具体实例名，只发 `/dev-lead`（或 `/dev-lead <任务描述>`），Hook 会按目录和关键词零 Token 展示 `[渐进式路由推荐]` 与已有实例列表，选定后即可接管。
- **恢复后的对账核实**：恢复后大管家会自动先核收磁盘 `reports/*.summary.md` 里已经落盘但尚未结单的简报，并用 `manage_subagents(list)` 检查在途子代理在线状态，确保不丢单。

## 2. 遇到 `PreToolUse` 硬闸门或安全插件拦截怎么办？

`core/gate.py` 会先判 4 条不可绕过的内核硬红线，内核放行后再运行已启用的插件安全闸门，每次拦截都会给出明确原因和可执行解法：

1. **旧窗口归属失效（`owner_mismatch`）**：
   - 原因：另一个窗口或另一个客户端已经用 `/dev-lead <实例名>` 接管了这个实例，更新了 `dev-lead.db` 中的归属会话。
   - 解法：如果本就打算在新窗口干活，直接关闭旧窗口；如果确定把控制权夺回当前窗口，在当前窗口发一句 `/dev-lead <实例名>` 即可重新接管。查看当前归属：`python3 core/cli.py instance get-owner --name <实例名>`。
2. **禁止直接修改 `state.md` 或 `dev-lead.db`（`readonly_projection`）**：
   - 原因：`<实例名>/state.md` 是 SQLite 内核的单向只读投影文件，直接改文件会被下次事务覆盖，且容易改坏格式。
   - 解法：在对话里让大管家执行，或在终端用 `python3 core/cli.py task|decision|instance ...` 写入（提交后自动刷新 `state.md` 并推送面板更新）。
3. **跨大管家越界读写（`cross_lead_boundary`）**：
   - 原因：当前会话绑定了大管家 A，却试图读写 `~/.local/share/dev-lead/B/`（`preferences.md` 始终允许；总管 `role=meta` 仅允许只读其他大管家的 `reports/*.summary.md`）。
   - 解法：需要跨管家协作时改用 `python3 core/cli.py dispatch`（总管派单）或 `handoff`（移交单号），或新开窗口切到目标大管家。
4. **外部单号活跃防撞单（`ext_ref_collision`）**：
   - 原因：你派发或操作的单号（例如 `#1042`）正由另一位大管家活跃处理。
   - 解法：确认需要转交当前大管家接手时，直接执行拦截提示中给出的命令：
     ```bash
     python3 core/cli.py handoff --ext-ref "#1042" --from <原大管家> --to <当前大管家> --note "接手原因"
     ```
5. **内置安全插件拦截（`builtin.git-safety-gate` / `builtin.protected-device-guard`）**：
   - 原因：命中了 `git push --force/-f`、`git reset --hard`、直接写 `.env`（`.env.example/.sample/.template` 放行），或未经同意对 `preferences.md` 中列出的受保护设备执行 `adb`/`hdc`/`idevice*`/`fastboot`/`ssh`/`scp` 写入命令。
   - 解法：高危操作请由人工在终端自行核实执行；若 `fail_closed` 插件因配置异常导致误拦截，它绝不会自动静默放行，你可以按提示显式停用逃生并排查：
     ```bash
     python3 core/cli.py plugin disable builtin.protected-device-guard
     python3 core/cli.py plugin doctor
     ```

## 3. 插件不生效、显示 `untrusted` / `tripped` 熔断，或面板卡片提示“不支持样式”怎么办？

先跑一遍内置体检命令，所有插件问题都会给出直接的人话诊断：

```bash
python3 core/cli.py plugin sync
python3 core/cli.py plugin doctor
```

| 现象 / 状态 | 原因 | 解决方法 |
|---|---|---|
| 工作区插件显示 `untrusted` | `<workspace>/.dev-lead/plugins/` 下的可执行插件默认挂起，或者插件代码被修改导致 SHA-256 指纹变化 | 人工检查代码确认安全后运行 `python3 core/cli.py plugin trust <id> --workspace <仓库路径>` 重新锁定指纹 |
| 顶栏出现「`<插件名> 已熔断`」胶囊（`tripped`） | `fail_open` 插件连续报错或超时 3 次，内核自动熔断 10 分钟（指数退避上限 60 分钟）保护主链路 | 用 `plugin doctor` 查看 `last_error` 定位原因（如缺少环境变量或本机 `gh`/Webhook 不可达）；修好后可执行 `plugin enable <id>` 恢复，或等冷却结束后自动重试 |
| 升级插件报错要求重新授权 | 新版本比旧版本多申请了 `permissions`（如新增 `env`/`network`/`exec` 或内核写权限），内核禁止静默提权 | 核对新增权限无风险后加 `--approve-permissions` 重跑 `python3 core/cli.py plugin upgrade <id> <source> --approve-permissions` |
| 面板卡片提示「当前面板版本暂不支持该卡片样式，已按纯文本展示」 | 新版插件写入了当前面板还不认识的未来组件 `kind`（例如 `chart_v2`），面板已自动安全降级渲染 `title + fallbackText` | 业务信息不受影响；如需完整样式，运行 `./update.sh` 升级主面板即可 |
| 按钮点击返回 `403` | 请求的 `action` 不在该插件清单 `contributes.panelSlots[*].allowedActions` 白名单中，或未携带有效 Token/Cookie | 检查插件清单的 `allowedActions` 声明并执行 `python3 core/cli.py plugin sync` 刷新索引 |
| 想彻底删掉某个私有插件且不留残留 | 普通 `uninstall` 默认保留 `plugin_kv` 以便后续重装复用配置 | 加 `--purge-data` 参数：`python3 core/cli.py plugin uninstall <id> --purge-data`（单事务清空 4 张插件表与私有目录，绝不动核心 7 张业务表） |

## 4. 云端状态同步报错、版本冲突或出现 `preferences.conflict-*.md` 怎么办？

先用两条纯本地/无副作用命令看清当前状态与远端连通性：

```bash
python3 core/cli.py sync status
python3 core/cli.py sync probe
```

### 常见同步报错与解法

| 现象 / 报错 | 原因 | 解决方法 |
|---|---|---|
| `sync configure` 报错「拒绝在明文配置中保存敏感键」 | 试图通过 `--set` 或 `--config-json` 把 `token`/`password`/`secret`/`accessKey`/`secretKey` 写入 SQLite 配置 | 去掉敏感配置键，按提示改为 `export` 对应环境变量（完整变量名见第 5 章对照表），然后用 `sync probe` 校验 |
| 提示「默认强制使用 HTTPS，已拒绝明文 `http://`」或「禁止内嵌用户名或密码」 | 远端 URL 使用了明文 `http://` 或写了 `https://user:pass@host` | 正式环境改用 `https://` 并去掉 URL 内嵌凭据；仅在本地联调（如本机 MinIO `http://127.0.0.1:9000`）时显式追加 `--set allowInsecureHttp=true` |
| `sync probe` 提示 GitHub 仓库是公开仓库（public） | 目标仓库可见性为 public，快照会暴露任务标题与决策记录 | 立刻把仓库改为 Private 或另建私有库，再重新运行 `sync configure --backend github --set repo=<私有库>` |
| 推送遇连续版本冲突（GitHub 409/422、S3 412/409、WebDAV 412/423） | 多台机器正在高频并发写同一远端对象，内核自动执行了 3 次 `fetch → 合并 → 重试 put` 后仍被抢写 | 稍等几秒再执行 `python3 core/cli.py sync now`（或在面板 `cloud-sync` 卡片点「立即同步」），合并无损不丢数据 |
| S3 后端返回 `HTTP 501` 提示不支持条件写 | 该对象存储版本未实现 `If-Match` / `If-None-Match` 条件写头，内核为防并发静默覆盖拒绝盲写 | 升级服务端版本或改用支持条件写的存储（如 AWS S3 / Cloudflare R2 / 新版 MinIO / 坚果云 WebDAV / GitHub） |
| 提示 `minReaderEnvelopeVersion` 过高（`SyncVersionError`）或 `contentSha256` 校验失败（`SyncIntegrityError`） | 远端快照由更新版内核生成（Fail-Closed 拒载），或远端文件被手动改坏/传输截断 | 版本过旧时先运行 `./update.sh` 升级；若远端文件损坏，先用 `sync export --out ~/backup.json` 留底，确认本机状态完好后排查远端对象 |

### 冲突恢复与秒级回滚

1. **处理 `preferences.conflict-<timestamp_ms>.md`**：
   - 当两台机器在两次同步之间同时修改了 `preferences.md`，内核会自动保留较新版本，并把被覆盖的完整内容写入 `~/.local/share/dev-lead/preferences.conflict-<timestamp_ms>.md`（`0600` 权限）。
   - 用 `diff` 比对两份文件，把需要留下的规则合进 `~/.local/share/dev-lead/preferences.md`，删掉冲突备份文件后再执行一次 `python3 core/cli.py sync now` 即可双端对齐：
     ```bash
     diff -u ~/.local/share/dev-lead/preferences.md ~/.local/share/dev-lead/preferences.conflict-*.md
     # 手动合并完成后删除冲突备份并同步
     rm ~/.local/share/dev-lead/preferences.conflict-*.md
     python3 core/cli.py sync now
     ```
2. **查看并发 `ext_ref` 去重记录（`task_ext_ref_conflict`）**：
   - 两台机器同时新建了相同外部单号（如 `#1042`）的进行中任务时，内核会自动保留胜出任务，把重复任务标为 `cancelled` 并在其子行注明 `[云同步去重] ...`，同时把详情记入 `sync status` 的 `lastConflicts`。确认无误无需手动操作；如需改由另一大管家跟进，直接执行 `core/cli.py handoff`。
3. **合并后想秒级回滚到同步前状态**：
   - 每次真正落盘前，内核都会自动用 `conn.backup()` 生成滚动热备 `~/.local/share/dev-lead/dev-lead.db.bak-pre-sync`（`0600`）。如需还原，先停掉面板进程再替换数据库文件：
     ```bash
     # 1. 若独立面板在运行，先停止服务
     [ -f ~/.local/share/dev-lead/.panel-standalone.pid ] && kill "$(cat ~/.local/share/dev-lead/.panel-standalone.pid)" 2>/dev/null || true

     # 2. 用同步前热备恢复（同时清理残留 WAL/SHM）
     cp ~/.local/share/dev-lead/dev-lead.db.bak-pre-sync ~/.local/share/dev-lead/dev-lead.db
     rm -f ~/.local/share/dev-lead/dev-lead.db-wal ~/.local/share/dev-lead/dev-lead.db-shm
     ```
4. **暂时停用云端同步**：
   ```bash
   python3 core/cli.py sync configure --disable
   ```
   停用后立刻停止所有网络同步并自动移除面板 `cloud-sync` 卡片，本地业务账本不受任何影响。

## 5. 在 Claude Code / Codex / Cursor 下怎么用决策面板和拍板？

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

## 6. 可以直接手动修改 `preferences.md`、`local.md` 或 `state.md` 吗？

**记住分工即可：`preferences.md`、`local.md` 和仓库里的 `.dev-lead*.md` 随时可以手改，`state.md` 仅供只读速览、改状态和实例专属规则请走对话、面板或 `core/cli.py`。**

- **`preferences.md` 与 `local.md`（纯 Markdown，可自由手改）**：通用习惯改 `~/.local/share/dev-lead/preferences.md`（可云同步），本机受保护设备与本地覆写改 `~/.local/share/dev-lead/local.md`（永不云同步，Gate 3 显式放行）。保存后活跃大管家下一轮 Hook 会按层自动增量同步，面板也会立即感知。
- **`<实例名>/state.md`（单向只读投影，禁止手改）**：文件首行带有 `<!-- dev-lead:projection:readonly -->` 标记，由 `~/.local/share/dev-lead/dev-lead.db` 每次事务提交后自动生成。手改会被 `PreToolUse` 拦截，且会被下次内核写入覆盖。如需在命令行直接修改实例、专属角色规则、任务或待拍板，请使用统一写入口：
  ```bash
  # 更新实例职责、关键词或专属角色规则（支持 --rules-file <path|->）
  python3 core/cli.py instance upsert --name frontend --scope "负责前端决策工作台" --keyword "ui,css,panel" --rules "专注交互一致性与无障碍审查"

  # 新增或结单一条进行中任务
  python3 core/cli.py task create --lead frontend --code T19 --title "排查移动端滚动" --ext-ref "#2088"
  python3 core/cli.py task complete --task-id <task-id>

  # 新增或结单一条待拍板（省略 --decision-id 时按实例历史自动分 P#）
  python3 core/cli.py decision create --lead frontend --title "是否发布桌面端？" --opt "A*: 立即发布 | 校验全绿" --opt "B: 延后"
  python3 core/cli.py decision resolve --lead frontend --decision-id P1 --option "修复并重发 PR"
  ```
- **不要直接用外部工具手改 `dev-lead.db` 或 `.rev`**：统一通过 `core/cli.py`、面板或大管家对话操作，才能保证事务完整性、只读 `state.md` 同步与面板实时刷新。

## 7. 面板打不开、无法预览本地文件，或界面还是旧版本怎么办？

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

## 8. 执行 `./update.sh` 被跳过（`skipped_dirty` / `skipped_branch` / `skipped_diverged`）怎么办？

这是更新器的安全护栏在保护你的本地代码，绝不会强拉或覆盖未提交修改。按状态码处理即可：

| 返回状态 | 原因 | 解决方法 |
|---|---|---|
| `skipped_dirty` | 仓库工作区有未提交改动 | 运行 `git status` 检查，提交或 `git stash` 后再执行 `./update.sh`；若只想同步本地已有代码到插件目录，直接跑 `./update.sh --force-sync`（提示：私有插件请放在 `~/.local/share/dev-lead/plugins/`，不要改动主仓库） |
| `skipped_branch` | 当前不在允许自动更新的主分支（默认 `main`/`master`） | 切回主分支（`git checkout main`）后再更新，或临时显式指定 `DEV_LEAD_UPDATE_BRANCH=<分支名> ./update.sh` |
| `skipped_diverged` | 本地分支与远程分叉，无法 `merge --ff-only` | 手动运行 `git fetch origin`，按需 `git rebase` 或解决冲突后再同步 |
| `offline` | 无法访问 Git 远程仓库 | 检查网络或远程权限；离线时仍可用 `./update.sh --force-sync` 同步本地插件副本 |

## 9. 如何无损升级（含 Schema v5 回滚保障）或安全卸载 `dev-lead`？

### 安全升级与热备保障

```bash
cd /path/to/dev-lead

# 1. 先只读确认远程新版本与状态
./update.sh --check

# 2. 执行安全快进更新，自动同步已装组件并刷新插件索引
./update.sh

# 3.（可选）检查全部插件与云同步后端状态
python3 core/cli.py plugin doctor
python3 core/cli.py sync backends
```

- **Schema 变更与自动热备**：本地数据库使用 SQLite WAL Schema v5（核心表 + 硬内核 5 表 + `memories`/`memories_fts` + 4 张隔离插件表，且 `min_reader_schema_version = 1`）；首次触发 Schema 顺序迁移（如 v4 → v5 保存 `dev-lead.db.bak-v4`）或云同步合并落盘前，内核都会先调用 SQLite `conn.backup()` 保存 `0600` 热备文件，保障本机已有账本随时可恢复。
- **未启用云同步零干扰**：未配置云同步时全程纯本地运行、零网络开销；已配置时可随时执行 `python3 core/cli.py sync configure --disable` 停用。

### 标准卸载（完整保留历史状态与私有插件）

```bash
cd /path/to/dev-lead
./uninstall.sh
```

`uninstall.sh` 依据已发现的插件清单只会移除：
- `~/.agents/skills/dev-lead` 及各客户端 `skills/dev-lead` 软链；
- 各端配置文件中属于 `dev-lead` 的 Hook 条目（**完整保留**你原有的其他 Hook 与配置）；
- `~/.gemini/config/plugins/dev-lead-panel/` Sidecar 插件。

你的 `dev-lead.db`、私有插件目录 `plugins/`、`preferences.md`、`local.md`、只读 `state.md` 与所有历史简报（`~/.local/share/dev-lead/`）都会被**完整保留**。

### 彻底清理所有本地数据（不可恢复）

如果确认不再需要任何历史状态、数据库、私有插件和报告，在执行 `./uninstall.sh` 之后继续执行：

```bash
# 1. 若独立面板仍在后台运行，先停止服务
[ -f ~/.local/share/dev-lead/.panel-standalone.pid ] && kill "$(cat ~/.local/share/dev-lead/.panel-standalone.pid)" 2>/dev/null || true

# 2. 删除本地全部状态数据（请先确认无需备份）
rm -rf ~/.local/share/dev-lead

# 3. 按需删除本地克隆的 dev-lead 仓库目录
```
