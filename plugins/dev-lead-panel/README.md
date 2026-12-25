# Dev Lead Panel (`dev-lead-panel`)

Self-contained "Decision Workbench + Watchdog Health Radar + Controlled 4-Slot Plugin SDUI" Web UI for [dev-lead](https://github.com/rayyyduan/dev-lead) (v0.7.0, zero npm dependencies, ultra-thin Node.js HTTP/SSE gateway over Python SQLite WAL microkernel + modular native browser ESM/CSS).

既可作为 Antigravity Desktop 的原生 Aux-Pane Sidecar 插件运行，也可通过仓库根目录 `./scripts/dev-lead-panel.sh --open` 脱离桌面端独立启动，为 Antigravity、Claude Code、Codex、Cursor 及自定义 Harness 插件提供统一的决策拍板、在途监控、云端状态同步与插件扩展工作台。

## 核心功能（v0.7.0）

- **极薄网关架构（直连 `core/cli.py` SQLite WAL Schema v2 内核）**：
  - 启动时自动调用 `core/cli.py migrate` 幂等无损迁移旧数据至 `~/.local/share/dev-lead/dev-lead.db`（原文件原样保留，升级 Schema v2 自动保留 `dev-lead.db.bak-v1` 热备）；
  - 所有快照查询、拍板记录、稍后处理、待消化追踪、审计日志、云端状态同步与插件状态查询统一走 SQLite 事务，Node 端仅通过 `rev-watcher.mjs` 监听 `.rev` 与 `preferences.md` 推送 SSE（80ms 防抖），彻底消除文件回声风暴；
  - 前端拆为 `styles/` 下 11 份独立 CSS 模块（含 `plugin-slots.css`）与 `client/` 下 17 份原生浏览器 ESM 模块（含 `render-plugin-slots.js`），每份文件均严格控制在 ≤ 500 行以内。
- **4 槽位受控 SDUI 插件渲染器（零任意 JS/CSS 注入）**：
  - 内核 `core/plugins/ui_slots.py` 在 `/api/decisions` 与 `/api/overview` 快照中纯只读装配 `pluginSlots`（老快照缺少该字段时静默隐藏空槽），覆盖 **4 个固定语义槽位**：
    - `topbar_badge`：顶栏右侧轻量状态胶囊（含已熔断 `tripped` 插件的自动合成提醒胶囊）；
    - `overview_card`：在途总览页扩展卡片区（如已配置云同步后端的 `cloud-sync`「云端状态同步」卡片、`github-intake` 滞留 PR、`repo-health-patrol` 健康巡检、`local-daily-brief` 日报卡），仅挂载清单白名单 `allowedActions` 动作按钮（如云同步卡片的「立即同步」`sync_now`）；
    - `decision_meta_row`：单条待拍板卡片元信息下方的外部工单 / PR 状态条；
    - `drawer_tab`：底部可折叠扩展抽屉。
  - **6 种受控 v1 原语**：`badge`、`stat_row`、`alert_list`、`key_value`、`markdown_card`（复用 `client/markdown.js` 防 XSS）、`link`（外链仅放行 `http://` / `https://`，严格拦截 `javascript:` / `data:` / `vbscript:` / `file:`）；
  - **强制向前兼容降级**：遇到未知未来 `kind`（如 `chart_v2`）时不报错、不白屏，安全转义渲染 `title + fallbackText` 并附柔和版本提示。
- **宽屏三栏联动 / 窄屏精简双形态交互**：
  - **超宽屏（`≥ 1180px`）**：三栏联动工作台——左侧常驻 Queue Rail（按挂起时长排序，显示实例名、声明式 Harness 徽章、Issue 号、等待时长与证据微图标，以及底部稍后处理区）+ 中央决策信与统一回复框 + 右侧 Quick Look 证据预览分栏；
  - **中宽屏（`900px–1179px`）**：左侧 Queue Rail + 中央主舞台；打开右侧 Quick Look 时自动折叠左侧队列并切出精简顶部队列条，保持舒适双栏；
  - **窄屏侧边栏（`< 900px`）**：单栏专注视图 + 顶部精简队列条（`1 / N` + 进度条 + 下拉快速跳转）；窄屏 Quick Look 以覆盖层挂载在当前视图上方，**保持底部回复区常驻固定**；切题时若预览已打开，自动平滑同步至下一条的首个可预览证据。
- **可视化证据卡与高效率决策流**：
  - 截图证据直接渲染缩略图卡片，录屏 / 详报 / 外链以图标卡片呈现，支持快捷键 `E`（详报）、`R`（录屏/截图）、视频 `Space` 播放暂停与 `←`/`→` ±5 秒、多图 `←`/`→` 切换，以及 Markdown 详报随变更实时热刷新；
  - 垂直选项行清晰易扫，带 `★` 推荐项支持一键「**直接发**」；每次发送进入 5 秒乐观真撤销窗口（`150ms` 切入下一条，按 `Z` 或点撤销零副作用撤回；关闭页面由 `pagehide` + `keepalive` 自动刷出）；
  - 统一回复框支持选项芯片 + 补充条件 + 自由方案，内置中文输入法 IME 防误发守卫与 5 秒服务端去重锁；发送后在 SQLite `decisions.pending_ack_json` 中持久追踪消化进度（10 分钟 TTL，大管家结单后自动核销，卡住时可一键「放回队列」）。
- **升级版「在途总览」（顶栏分段切换或快捷键 `O`）**：
  - 顶部汇总进行中、监听数与 **Watchdog 健康摘要胶囊**（待收菜 / 疑似停滞 / 可启动），下方同步渲染已启用插件写入的 `overview_card` 扩展卡片；配置云端状态同步后端后，此处会自动显示 `cloud-sync` 卡片（展示同步后端、上次同步时间、状态概览与同步状态），点击「**立即同步**」按钮直接经 `POST /api/plugins/:id/action` 触发 `sync_now` 双向同步并刷新面板；切换或停用后端会自动清理旧卡片；
  - 按实例展示 `[总管]` 徽章、声明式 **Harness 徽章**（由快照 `harnesses` 驱动，新增第 5 客户端自动生效）、职责范围、工作目录、监听项、带 **Watchdog 5 态健康徽章**与 `flash` 轻标签的在途任务、最新 ≤ 4 条简报及可折叠审计记录。
- **双主题支持与安全加固**：
  - **Antigravity 宿主内** 100% 自动跟随宿主背景亮度与 `theme-change`；**独立浏览器**支持 `?theme=dark|light|system` > `localStorage` > 系统偏好与左上角「外观」菜单切换；`styles/plugin-slots.css` 100% 复用 `tokens.css` 变量，双主题天然一致；
  - 仅监听 `127.0.0.1`；独立浏览器首次携带 `/?token=...` 访问后签发 `HttpOnly; SameSite=Strict` Cookie 并 `302` 清理地址栏 Token；`/api/file` 严格白名单 + `realpathSync` 防逃逸 + `nosniff` + SVG `sandbox` CSP + Range `206`；
  - `updater-bridge.mjs` 直接委托根目录 `update.sh --json` 执行检查与安全快进同步（同步后自动幂等 `plugin sync`），独立浏览器模式下绝不自杀退出。

## 声明式多端异步投递机制（`lib/infra/transport.mjs`）

`transport.mjs` 已清零硬编码客户端分支，直接读取内置/用户插件清单与快照 `harnesses` 中的 `transportSpec`，统一归约到两类通用执行器，并同步原子写入 `pending_ack` 与 `events` 审计表：

| 目标 Harness | 声明式 `transportSpec.mode` | 可选增强 / 降级机制 |
|---|---|---|
| **Antigravity** | `agentapi`（`agentapi send-message --as-user`，自动对齐跨项目 `ANTIGRAVITY_PROJECT_ID`） | `agentapi` 不可用时默认自动降级写入 SQLite `inbox`（`inbox_queued`）；设 `DEV_LEAD_INBOX_FALLBACK=0` 可关闭降级 |
| **Claude Code** | `inbox_queued`（原子写入 SQLite `inbox` 表，由 Claude Code 下轮 Hook 自动排空注入） | 设置 `DEV_LEAD_CLAUDE_CLI_DISPATCH=1` 时，入库后按清单 `wakeupArgs` 模板以 `detached + unref()` 非阻塞唤醒 `claude --resume <id> -p ...` |
| **Codex** | `inbox_queued`（原子写入 SQLite `inbox` 表，由 Codex 下轮 Hook 自动排空注入） | 设置 `DEV_LEAD_CODEX_CLI_DISPATCH=1` 时，入库后按清单 `wakeupArgs` 模板以 `detached + unref()` 非阻塞唤醒 `codex exec resume <id> ...` |
| **Cursor** | `inbox_queued`（原子写入 SQLite `inbox` 表，由 Cursor 下轮 Hook 自动排空注入） | 无额外依赖，跨窗口/跨端即刻可靠落盘 |
| **自定义第 5 客户端** | 按插件 `dev-lead-plugin.json` 中 `contributes.harnesses[0].transportSpec` 自动驱动 | 无需修改面板代码即可接入 `inbox_queued` 与可选 CLI 唤醒 |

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
| `GET /health` | 健康检查，返回 `service`、`version`（`0.7.0`）、`port`、`pid`、`devLeadHome`、`tokenRequired`、`updateMode`、`uptimeMs` |
| `GET /api/decisions` | 转发 `core/cli.py decisions-snapshot` 获取当前 Scope 下的待拍板队列、实例元数据、`harnesses` 声明式徽标元数据、4 槽位只读 `pluginSlots`、稍后处理项与等待消化项；纯只读不写盘 |
| `GET /api/overview` | 转发 `core/cli.py overview-snapshot` 获取「在途总览」结构化数据：含 Watchdog 5 态健康评估、最新简报（≤ 4 条）、审计记录（≤ 6 条）、`harnesses` 元数据与 4 槽位只读 `pluginSlots`（含 `cloud-sync` 卡片）；纯只读不写盘 |
| `GET /api/plugins` | 透传 `core/cli.py plugin list`（支持 `?status=` / `?layer=` 过滤），返回已登记插件清单、运行状态、兼容结果与熔断诊断 |
| `POST /api/plugins/:id/action` | 经 Token/Cookie 鉴权与 64 KiB 请求体上限校验后，转发 `core/cli.py plugin action`；内核强制检查 `action` 位于该插件清单 `allowedActions` 白名单（越权返回 `403`）；云同步插件的 `sync_now` 直调 `sync_runner.sync_now`；执行成功原子落盘并广播 `state_changed` SSE |
| `POST /api/decide` | 投递用户拍板决定（经声明式 `transport.mjs` 分发至 `agentapi` 或 SQLite `inbox` + 可选非阻塞唤醒），带 5 秒内存去重锁，事务写入 `pending_ack` 与 `events` 并广播 SSE |
| `POST /api/snooze` / `POST /api/unsnooze` | 调用 `core/cli.py decision-snooze` 延后（`15m` / `1h` / `tomorrow` 或 `untilMs`）或恢复稍后处理项并记审计 |
| `POST /api/pending-ack/clear` | 调用 `core/cli.py pending-ack-clear` 释放卡住的待消化条目（支持单条 `key` 或 `all: true`）并记 `ack_cleared` 审计 |
| `GET /api/update/status` | 经 `updater-bridge.mjs` 查询更新与本地插件漂移状态（12 小时 `.update-check.json` 节流缓存，传 `?force=1` 实时检查） |
| `POST /api/update/apply` | 委托 `update.sh --json` 执行安全快进更新或 `--force-sync`（同步后自动幂等 `plugin sync`）；护栏不满足返回 `409`，仅在 Sidecar 托管模式触发优雅热重启并广播 `update_available` SSE |
| `GET /api/events` | SSE 实时推送流（15 秒心跳），推送 `state_changed`（由 `.rev` / `preferences.md` 80ms 防抖或写操作触发）与 `update_available` |
| `GET/HEAD /api/file` | 严格白名单只读文件接口（`?lead=<name>&path=<path>`），白名单由内核快照实时提供，支持 `Range 206` 视频流式播放、图片缩略图与 Markdown 详报读取 |
| `GET/HEAD /api/media` | 兼容旧版只读媒体接口（仅放行音视频/图片且禁止隐藏文件） |
| `GET /api/state` | 兼容旧版实例状态接口（`?conversationId=...&instance=...`） |
| `POST /_sidecar/get-conversation-metadata` & `/_sidecar/send-message` | Antigravity 宿主兼容桥接接口 |

## 环境变量说明

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `DEV_LEAD_HOME` | `~/.local/share/dev-lead` | 大管家状态数据与用户私有插件目录 |
| `ANTIGRAVITY_SIDECAR_WEB_PORT` | `0`（随机空闲端口） | Sidecar 服务监听的 `127.0.0.1` 端口（独立启动器亦支持 `DEV_LEAD_PANEL_PORT`） |
| `ANTIGRAVITY_SIDECAR_UI_TOKEN` | 宿主注入 / 启动器随机生成 | `/api/*` 与 `/_sidecar/*` 共享鉴权 Token（子进程插件执行时强制剥离） |
| `ANTIGRAVITY_CONVERSATION_ID` | 无 | 默认关联的当前会话 ID |
| `ANTIGRAVITY_AGENTAPI_EXE` / `ANTIGRAVITY_LS_ADDRESS` / `ANTIGRAVITY_CSRF_TOKEN` | 宿主注入 | Antigravity Language Server `agentapi` 通信参数 |
| `DEV_LEAD_STALL_MINUTES` | `25` | Watchdog 判定在途任务 `stalled`（疑似停滞）的分钟阈值 |
| `DEV_LEAD_AUTO_UPDATE` | 读取 `preferences.md`（默认 `notify`） | 更新策略：`notify`（仅提示）/ `auto`（空闲静默更新）/ `off`（关闭） |
| `DEV_LEAD_UPDATE_BRANCH` | `main` / `master` | 允许执行快进自动更新的受控分支名 |
| `DEV_LEAD_SUPERVISED` | 自动检测宿主环境 | 显式声明是否处于托管重启环境（`0` 禁止自退出，`1` 允许托管重启） |
| `DEV_LEAD_INBOX_FALLBACK` | `1`（默认开启） | Antigravity `agentapi` 失败时自动降级写入 SQLite `inbox`；设为 `0` 可关闭降级 |
| `DEV_LEAD_CLAUDE_CLI_DISPATCH` / `DEV_LEAD_CLAUDE_BIN` / `DEV_LEAD_CLAUDE_WAKEUP_ARGS` | `0` / `claude` / 空 | 设为 `1` 时，写入 SQLite `inbox` 后以非阻塞方式唤醒 `claude --resume`（支持追加自定义参数） |
| `DEV_LEAD_CODEX_CLI_DISPATCH` / `DEV_LEAD_CODEX_BIN` / `DEV_LEAD_CODEX_WAKEUP_ARGS` | `0` / `codex` / 空 | 设为 `1` 时，写入 SQLite `inbox` 后以非阻塞方式唤醒 `codex exec resume --skip-git-repo-check --dangerously-bypass-hook-trust` |
| `DEV_LEAD_DISABLE_ASYNC_PUMP` | `0` | 设为 `1` 时关闭内核事件写入后的短命异步事件泵 |
