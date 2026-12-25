# Dev Lead Panel (`dev-lead-panel`)

Self-contained "Decision Workbench + Watchdog Health Radar" Web UI for [dev-lead](https://github.com/rayyyduan/dev-lead) (v0.5.0, zero npm dependencies, ultra-thin Node.js HTTP/SSE gateway over Python SQLite WAL kernel + modular native browser ESM/CSS).

既可作为 Antigravity Desktop 的原生 Aux-Pane Sidecar 插件运行，也可通过仓库根目录 `./scripts/dev-lead-panel.sh --open` 脱离桌面端独立启动，为 Antigravity、Claude Code、Codex 与 Cursor 提供统一的决策拍板与在途监控工作台。

## 核心功能（v0.5.0）

- **极薄网关架构（直连 `core/cli.py` SQLite WAL 内核）**：
  - 启动时自动调用 `core/cli.py migrate` 幂等无损导入 v0.4.0 散落文件至 `~/.local/share/dev-lead/dev-lead.db`（原文件原样保留）；
  - 所有快照查询、拍板记录、稍后处理、待消化追踪与审计日志统一走 SQLite 事务，Node 端仅通过 `rev-watcher.mjs` 监听 `.rev` 与 `preferences.md` 推送 SSE（80ms 防抖），彻底消除文件回声风暴；
  - 前端拆为 `styles/` 下 10 份独立 CSS 模块与 `client/` 下 16 份原生浏览器 ESM 模块，每份文件均控制在 ≤ 500 行以内。
- **宽屏三栏联动 / 窄屏精简双形态交互**：
  - **超宽屏（`≥ 1180px`）**：三栏联动工作台——左侧常驻 Queue Rail（按挂起时长排序，显示实例名、Harness 徽章、Issue 号、等待时长与证据微图标，以及底部稍后处理区）+ 中央决策信与统一回复框 + 右侧 Quick Look 证据预览分栏；
  - **中宽屏（`900px–1179px`）**：左侧 Queue Rail + 中央主舞台；打开右侧 Quick Look 时自动折叠左侧队列并切出精简顶部队列条，保持舒适双栏；
  - **窄屏侧边栏（`< 900px`）**：单栏专注视图 + 顶部精简队列条（`1 / N` + 进度条 + 下拉快速跳转）；窄屏 Quick Look 以覆盖层挂载在当前视图上方，**保持底部回复区常驻固定**；切题时若预览已打开，自动平滑同步至下一条的首个可预览证据。
- **可视化证据卡与高效率决策流**：
  - 截图证据直接渲染缩略图卡片，录屏 / 详报 / 外链以图标卡片呈现，支持快捷键 `E`（详报）、`R`（录屏/截图）、视频 `Space` 播放暂停与 `←`/`→` ±5 秒、多图 `←`/`→` 切换，以及 Markdown 详报随变更实时热刷新；
  - 垂直选项行清晰易扫，带 `★` 推荐项支持一键「**直接发**」；每次发送进入 5 秒乐观真撤销窗口（`150ms` 切入下一条，按 `Z` 或点撤销零副作用撤回；关闭页面由 `pagehide` + `keepalive` 自动刷出）；
  - 统一回复框支持选项芯片 + 补充条件 + 自由方案，内置中文输入法 IME 防误发守卫与 5 秒服务端去重锁；发送后在 SQLite `decisions.pending_ack_json` 中持久追踪消化进度（10 分钟 TTL，大管家结单后自动核销，卡住时可一键「放回队列」）。
- **升级版「在途总览」（顶栏分段切换或快捷键 `O`）**：
  - 顶部汇总进行中、监听数与 **Watchdog 健康摘要胶囊**（待收菜 / 疑似停滞 / 可启动）；
  - 按实例展示 `[总管]` 徽章、**Harness 徽章**（`Claude` / `Codex` / `Cursor`，Antigravity 默认不额外贴标）、职责范围、工作目录、监听项、带 **Watchdog 5 态健康徽章**（`待收菜` + 一键「看简报」/ `疑似停滞` / `等前置` / `可启动` / 正常）与 `flash` 轻标签的在途任务；
  - 展示最新 ≤ 4 条简报（支持展开/收起及「看详报」直连 Quick Look）以及可折叠的「**最近流转记录**」（来自 SQLite `events` 表的最新审计记录）。
- **双主题支持（宿主自适应 + 独立浏览器自由切换）**：
  - **Antigravity 宿主内**：100% 自动同步宿主 `--background` 亮度与 `theme-change` 消息；
  - **独立浏览器**：优先级 `?theme=dark|light|system` 查询参数 > `localStorage`（`devLeadPanel.themePreference.v1`）> 系统 `prefers-color-scheme`；也可在左上角范围菜单点击「**外观**」循环切换 `跟随系统 / 深色 / 浅色`（手动切换会自动清理地址栏中的 `?theme=`）。
- **Scope 隔离与安全加固**：
  - 宿主内默认聚焦当前对话实例（按 `conversationId` 隔离存于 `sessionStorage`），独立浏览器默认聚合全部实例（存于 `localStorage`），互不污染；
  - 仅监听 `127.0.0.1`；独立浏览器首次携带 `/?token=...` 访问后签发 `HttpOnly; SameSite=Strict` Cookie 并对顶级文档导航执行 `302` 清理地址栏 Token；
  - `/api/file` 严格限制在实例 `reports/` 与内核待拍板显式引用的白名单文件内，配合 `realpathSync` 防符号链接逃逸、`X-Content-Type-Options: nosniff`、SVG `sandbox` CSP 与 HTTP Byte-Range（`206 Partial Content`）安全流式传输。
- **内置一键热更新（复用 `update.sh --json`）**：
  - `updater-bridge.mjs` 直接委托根目录 `update.sh --json` 执行检查与安全快进同步，保留 12 小时节流与红点提示；
  - 仅在 Antigravity Sidecar 托管模式下自动优雅重启并由前端轮询 `/health` 无感刷新；独立浏览器模式下绝不自杀退出，同步完直接提示按需手动重启或刷新。

## 多端异步投递机制（`lib/infra/transport.mjs`）

`POST /api/decide` 从 SQLite 内核读取目标实例归属会话与 Harness，自动路由至对应投递通道，并同步原子写入 `pending_ack` 与 `events` 审计表：

| 目标 Harness | 默认投递方式（`delivery`） | 可选增强 / 降级机制 |
|---|---|---|
| **Antigravity** | `agentapi`（`agentapi send-message --as-user`，自动对齐跨项目 `ANTIGRAVITY_PROJECT_ID`） | `agentapi` 不可用时默认自动降级写入 SQLite `inbox`（`inbox_queued`）；设 `DEV_LEAD_INBOX_FALLBACK=0` 可关闭降级 |
| **Claude Code** | `inbox_queued`（原子写入 SQLite `inbox` 表，由 Claude Code 下轮 Hook 自动排空注入） | 设置 `DEV_LEAD_CLAUDE_CLI_DISPATCH=1` 时，在入库后以 `detached + unref()` 非阻塞唤醒 `claude --resume <id> -p ...` |
| **Codex** | `inbox_queued`（原子写入 SQLite `inbox` 表，由 Codex 下轮 Hook 自动排空注入） | 设置 `DEV_LEAD_CODEX_CLI_DISPATCH=1` 时，在入库后以 `detached + unref()` 非阻塞唤醒 `codex exec resume <id> ...` |
| **Cursor** | `inbox_queued`（原子写入 SQLite `inbox` 表，由 Cursor 下轮 Hook 自动排空注入） | 无额外依赖，跨窗口/跨端即刻可靠落盘 |

## 打开方式

- **Antigravity 侧边栏**：点击侧栏 `+` 选择 **Dev Lead Panel**，或在对话中点击 `[Dev Lead](sidecar://dev-lead-panel/panel/)`。
- **独立浏览器（Claude Code / Cursor / Codex / 大屏）**：
  ```bash
  ./scripts/dev-lead-panel.sh --open                # 前台启动并打开浏览器
  ./scripts/dev-lead-panel.sh --background --open   # 后台启动并打开浏览器
  ```
  或直接打开运行中实例写入的 `~/.local/share/dev-lead/.panel-url`（可追加 `&theme=light` / `&theme=dark` 指定主题）。

## HTTP API 参考

除 `/health`、静态资源与 `/preload.js` 外，所有 `/api/*` 与 `/_sidecar/*` 路由均受常量时间 Token 鉴权保护（支持 `X-Sidecar-Token` Header、`HttpOnly` Cookie 或 `?token=` Query）：

| 方法与路径 | 说明 |
|---|---|
| `GET /health` | 健康检查，返回 `service`、`version`（`0.5.0`）、`port`、`pid`、`devLeadHome`、`tokenRequired`、`updateMode`、`uptimeMs` |
| `GET /api/decisions` | 转发 `core/cli.py decisions-snapshot` 获取当前 Scope 下的待拍板队列、实例元数据（含 `harness`/`role`/`scope`/`alertCount`）、稍后处理项、等待消化项及在途/告警轻计数；纯只读不写盘 |
| `GET /api/overview` | 转发 `core/cli.py overview-snapshot` 获取「在途总览」结构化数据：含 Watchdog 5 态健康评估、最新简报（≤ 4 条）与 SQLite `events` 审计记录（≤ 6 条）；纯只读不写盘 |
| `POST /api/decide` | 投递用户拍板决定（经 `transport.mjs` 分发至 `agentapi` 或 SQLite `inbox` + 可选非阻塞唤醒），带 5 秒内存去重锁，事务写入 `pending_ack` 与 `events` 并广播 SSE |
| `POST /api/snooze` / `POST /api/unsnooze` | 调用 `core/cli.py decision-snooze` 延后（`15m` / `1h` / `tomorrow` 或 `untilMs`）或恢复稍后处理项并记审计 |
| `POST /api/pending-ack/clear` | 调用 `core/cli.py pending-ack-clear` 释放卡住的待消化条目（支持单条 `key` 或 `all: true`）并记 `ack_cleared` 审计 |
| `GET /api/update/status` | 经 `updater-bridge.mjs` 查询更新与本地插件漂移状态（12 小时 `.update-check.json` 节流缓存，传 `?force=1` 实时检查） |
| `POST /api/update/apply` | 委托 `update.sh --json` 执行安全快进更新或 `--force-sync`；护栏不满足时返回 `409`，仅在 Sidecar 托管模式触发优雅热重启并广播 `update_available` SSE |
| `GET /api/events` | SSE 实时推送流（15 秒心跳），推送 `state_changed`（由 `.rev` / `preferences.md` 80ms 防抖或写操作触发）与 `update_available` |
| `GET/HEAD /api/file` | 严格白名单只读文件接口（`?lead=<name>&path=<path>`），白名单由内核快照实时提供，支持 `Range 206` 视频流式播放、图片缩略图与 Markdown 详报读取 |
| `GET/HEAD /api/media` | 兼容旧版只读媒体接口（仅放行音视频/图片且禁止隐藏文件） |
| `GET /api/state` | 兼容旧版实例状态接口（`?conversationId=...&instance=...`） |
| `POST /_sidecar/get-conversation-metadata` & `/_sidecar/send-message` | Antigravity 宿主兼容桥接接口 |

## 环境变量说明

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `DEV_LEAD_HOME` | `~/.local/share/dev-lead` | 大管家状态数据目录 |
| `ANTIGRAVITY_SIDECAR_WEB_PORT` | `0`（随机空闲端口） | Sidecar 服务监听的 `127.0.0.1` 端口（独立启动器亦支持 `DEV_LEAD_PANEL_PORT`） |
| `ANTIGRAVITY_SIDECAR_UI_TOKEN` | 宿主注入 / 启动器随机生成 | `/api/*` 与 `/_sidecar/*` 共享鉴权 Token |
| `ANTIGRAVITY_CONVERSATION_ID` | 无 | 默认关联的当前会话 ID |
| `ANTIGRAVITY_AGENTAPI_EXE` / `ANTIGRAVITY_LS_ADDRESS` / `ANTIGRAVITY_CSRF_TOKEN` | 宿主注入 | Antigravity Language Server `agentapi` 通信参数 |
| `DEV_LEAD_STALL_MINUTES` | `25` | Watchdog 判定在途任务 `stalled`（疑似停滞）的分钟阈值 |
| `DEV_LEAD_AUTO_UPDATE` | 读取 `preferences.md`（默认 `notify`） | 更新策略：`notify`（仅提示）/ `auto`（空闲静默更新）/ `off`（关闭） |
| `DEV_LEAD_UPDATE_BRANCH` | `main` / `master` | 允许执行快进自动更新的受控分支名 |
| `DEV_LEAD_SUPERVISED` | 自动检测宿主环境 | 显式声明是否处于托管重启环境（`0` 禁止自退出，`1` 允许托管重启） |
| `DEV_LEAD_INBOX_FALLBACK` | `1`（默认开启） | Antigravity `agentapi` 失败时自动降级写入 SQLite `inbox`；设为 `0` 可关闭降级 |
| `DEV_LEAD_CLAUDE_CLI_DISPATCH` / `DEV_LEAD_CLAUDE_BIN` | `0` / `claude` | 设为 `1` 时，写入 SQLite `inbox` 后以非阻塞方式唤醒 `claude --resume` |
| `DEV_LEAD_CODEX_CLI_DISPATCH` / `DEV_LEAD_CODEX_BIN` | `0` / `codex` | 设为 `1` 时，写入 SQLite `inbox` 后以非阻塞方式唤醒 `codex exec resume` |
